# coding: utf-8
#

import json
import time
from collections import defaultdict, deque
from collections.abc import Iterator, Sequence
from copy import deepcopy
from itertools import batched
from string import hexdigits
from typing import Any, Literal
from uuid import UUID

from django.conf import settings
from django.core.cache import cache
from django.utils.translation import gettext_lazy as _
from ldap3 import BASE, NO_ATTRIBUTES, SIMPLE, Connection, Entry, Server, Tls
from ldap3.core.exceptions import (
    LDAPAttributeError,
    LDAPBindError,
    LDAPConfigurationError,
    LDAPExceptionError,
    LDAPInvalidDnError,
    LDAPInvalidFilterError,
    LDAPInvalidServerError,
    LDAPPasswordIsMandatoryError,
    LDAPSessionTerminatedByServerError,
    LDAPSocketOpenError,
    LDAPSocketReceiveError,
    LDAPUserNameIsMandatoryError,
)
from ldap3.utils.conv import escape_filter_chars
from ldap3.utils.dn import parse_dn

from common.const import LDAP_AD_ACCOUNT_DISABLE
from common.db.utils import close_old_connections
from common.utils import get_logger, timeit
from common.utils.http import is_true
from orgs.models import Organization
from orgs.utils import tmp_to_org
from settings.const import ImportStatus
from settings.ldap_tls import LDAPTLSUtil
from users.models import User, UserGroup
from users.utils import construct_user_email

logger = get_logger(__file__)

__all__ = [
    'LDAPConfig', 'LDAPServerUtil', 'LDAPCacheUtil', 'LDAPImportUtil',
    'LDAPSyncUtil', 'LDAP_USE_CACHE_FLAGS', 'LDAPTestUtil',
    'LDAPUserGroupMappingError', 'is_dn_groups_mapping',
    'extract_ou_values_from_dn', 'build_ldap_ou_group_name',
]

LDAP_USE_CACHE_FLAGS = [1, '1', 'true', 'True', True]
LDAP_GROUPS_MAPPING_DN = 'distinguishedname'
LDAP_GROUPS_MAPPING_MEMBER_OF = 'memberof'
LDAP_USER_GROUP_NAME_MAX_LENGTH = 128


class LDAPUserGroupMappingError(Exception):
    """Raised when LDAP group membership cannot be determined."""


def is_dn_groups_mapping(mapping):
    return str(mapping or '').strip().lower() == LDAP_GROUPS_MAPPING_DN


def is_memberof_groups_mapping(mapping):
    return str(mapping or '').strip().lower() == LDAP_GROUPS_MAPPING_MEMBER_OF


def unescape_dn_attribute_value(value):
    if not value:
        return value
    raw = bytearray()
    i = 0
    length = len(value)
    while i < length:
        ch = value[i]
        if ch != '\\' or i + 1 >= length:
            raw.extend(ch.encode('utf-8'))
            i += 1
            continue
        nxt = value[i + 1]
        if i + 2 < length and nxt in hexdigits and value[i + 2] in hexdigits:
            raw.append(int(value[i + 1:i + 3], 16))
            i += 3
            continue
        raw.extend(nxt.encode('utf-8'))
        i += 2
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError as e:
        raise LDAPUserGroupMappingError(
            _('Invalid LDAP distinguishedName encoding')
        ) from e


def extract_ou_values_from_dn(dn):
    if not dn or not str(dn).strip():
        raise LDAPUserGroupMappingError(
            _('LDAP user distinguishedName is empty, cannot map OU group')
        )
    try:
        rdns = parse_dn(dn, escape=False, strip=False)
    except LDAPInvalidDnError as e:
        raise LDAPUserGroupMappingError(
            _('Invalid LDAP distinguishedName: {}').format(dn)
        ) from e
    ou_values = []
    for attr, value, _sep in rdns:
        if str(attr).lower() == 'ou':
            ou_values.append(unescape_dn_attribute_value(value))
    if not ou_values:
        raise LDAPUserGroupMappingError(
            _('LDAP distinguishedName has no OU, cannot map user group: {}').format(dn)
        )
    return ou_values


def build_ldap_ou_group_name(ou_values, prefix='AD '):
    # Escape both the separator and the escape marker to keep OU paths distinct.
    path = '_'.join(value.replace('%', '%25').replace('_', '%5F') for value in ou_values)
    if not path:
        raise LDAPUserGroupMappingError(
            _('LDAP distinguishedName has no OU, cannot map user group')
        )
    group_name = f'{prefix}{path}'
    if len(group_name) > LDAP_USER_GROUP_NAME_MAX_LENGTH:
        raise LDAPUserGroupMappingError(
            _('LDAP OU group name exceeds {} characters: {}').format(
                LDAP_USER_GROUP_NAME_MAX_LENGTH, group_name
            )
        )
    return group_name


class LDAPConfig(object):

    def __init__(self, config=None, category=User.Source.ldap.value):
        self.server_uri = None
        self.bind_dn = None
        self.password = None
        self.start_tls = None
        self.search_ou = None
        self.search_filter = None
        self.attr_map = None
        self.auth_ldap = None
        self.category = category
        self.connect_timeout = getattr(settings, f'AUTH_{category.upper()}_CONNECT_TIMEOUT')
        if isinstance(config, dict):
            self.load_from_config(config)
        else:
            self.load_from_settings()

    def load_from_config(self, config: dict[str, Any]) -> None:
        self.server_uri = config.get('server_uri')
        self.bind_dn = config.get('bind_dn')
        self.password = config.get('password')
        self.start_tls = config.get('start_tls', False)
        self.search_ou = config.get('search_ou')
        self.search_filter = config.get('search_filter')
        self.attr_map = config.get('attr_map')
        self.auth_ldap = config.get('auth_ldap')
        timeout = config.get('connect_timeout')
        if timeout is not None:
            self.connect_timeout = int(timeout)
            if self.connect_timeout <= 0:
                raise LDAPConfigurationError('LDAP connect timeout must be positive')

    def load_from_settings(self):
        prefix = 'AUTH_LDAP' if self.category == User.Source.ldap.value else 'AUTH_LDAP_HA'
        self.server_uri = getattr(settings, f"{prefix}_SERVER_URI")
        self.bind_dn = getattr(settings, f"{prefix}_BIND_DN")
        self.password = getattr(settings, f"{prefix}_BIND_PASSWORD")
        self.start_tls = getattr(settings, f"{prefix}_START_TLS")
        self.search_ou = getattr(settings, f"{prefix}_SEARCH_OU")
        self.search_filter = getattr(settings, f"{prefix}_SEARCH_FILTER")
        self.attr_map = getattr(settings, f"{prefix}_USER_ATTR_MAP")
        self.auth_ldap = getattr(settings, prefix)


class LDAPServerUtil(object):

    def __init__(self, config=None, category=User.Source.ldap.value):
        if isinstance(config, dict):
            self.config = LDAPConfig(config=config, category=category)
        elif isinstance(config, LDAPConfig):
            self.config = config
        else:
            self.config = LDAPConfig(category=category)
        self._conn = None
        self._paged_size = self.get_paged_size()
        self.search_users = None
        self.search_value = None
        self._tls_util = LDAPTLSUtil(self.config.category)

    def _get_tls(self):
        cert_paths = self._tls_util.get_cert_paths()
        if not cert_paths:
            return None
        tls_kwargs = {}
        if cert_paths.get('ca'):
            tls_kwargs['ca_certs_file'] = cert_paths['ca']
        if cert_paths.get('cert'):
            tls_kwargs['local_certificate_file'] = cert_paths['cert']
        if cert_paths.get('key'):
            tls_kwargs['local_private_key_file'] = cert_paths['key']
        return Tls(**tls_kwargs) if tls_kwargs else None

    def _open_connection(
        self, bind: bool = False, user: str | None = None, password: str | None = None,
        authentication: Literal['ANONYMOUS', 'SIMPLE', 'SASL', 'NTLM'] | None = None,
    ) -> Connection:
        server_uri = self.config.server_uri or ''
        use_ldaps = server_uri.lower().startswith('ldaps://')
        tls = self._get_tls()
        server = Server(
            server_uri, use_ssl=use_ldaps, tls=tls, connect_timeout=self.config.connect_timeout
        )
        conn = Connection(
            server, user=user or self.config.bind_dn,
            password=password if password is not None else self.config.password,
            authentication=authentication, receive_timeout=self.config.connect_timeout
        )
        conn.open(read_server_info=False)
        try:
            if not use_ldaps and self.config.start_tls:
                conn.start_tls()
            if bind and not conn.bind():
                raise LDAPBindError(_('Bind DN or Password incorrect'))
        except Exception:
            conn.unbind()
            raise
        return conn

    def _create_connection(self):
        return self._open_connection(bind=True)

    @property
    def connection(self):
        if self._conn:
            return self._conn
        self._conn = self._create_connection()
        return self._conn

    @staticmethod
    def get_paged_size():
        paged_size = settings.AUTH_LDAP_SEARCH_PAGED_SIZE
        if isinstance(paged_size, int):
            return paged_size
        return None

    def paged_cookie(self):
        if self._paged_size is None:
            return None
        try:
            cookie = self.connection.result['controls']['1.2.840.113556.1.4.319']['value']['cookie']
            return cookie
        except Exception as e:
            logger.debug(e, exc_info=True)
            return None

    def iter_ldap_search_attributes(self) -> Iterator[str]:
        attr_map = self.config.attr_map or {}
        for attr, mapping in attr_map.items():
            if attr == 'groups' and is_dn_groups_mapping(mapping):
                continue
            if attr == 'groups' and is_memberof_groups_mapping(mapping):
                yield 'memberOf'
            elif mapping:
                yield mapping

    def get_search_filter_extra(self):
        extra = ''
        if self.search_users:
            mapping_username = self.config.attr_map.get('username')
            for user in self.search_users:
                extra += '({}={})'.format(
                    mapping_username, escape_filter_chars(user)
                )
            return '(|{})'.format(extra)
        if self.search_value:
            escaped_search_value = escape_filter_chars(self.search_value)
            for attr in self.iter_ldap_search_attributes():
                extra += '({}={})'.format(attr, '*{}*'.format(escaped_search_value))
            return '(|{})'.format(extra)
        return extra

    def get_search_filter(self):
        search_filter = self.config.search_filter % {'user': '*'}
        search_filter_extra = self.get_search_filter_extra()
        if search_filter_extra:
            search_filter = '(&{}{})'.format(search_filter, search_filter_extra)
        return search_filter

    @property
    def expand_nested_groups(self) -> bool:
        key = f'AUTH_{self.config.category.upper()}_EXPAND_NESTED_GROUPS'
        mapping = (self.config.attr_map or {}).get('groups')
        return getattr(settings, key, False) and is_memberof_groups_mapping(mapping)

    def search_user_entries_ou(self, search_ou: str, paged_cookie: bytes | None = None) -> None:
        search_filter = self.get_search_filter()
        attributes = list(self.iter_ldap_search_attributes())
        if self.expand_nested_groups and 'objectClass' not in attributes:
            attributes.append('objectClass')
        self.connection.search(
            search_base=search_ou, search_filter=search_filter,
            attributes=attributes, paged_size=self._paged_size,
            paged_cookie=paged_cookie
        )
        if self.connection.result['result'] != 0:
            raise LDAPExceptionError(_('LDAP user search failed'))

    @staticmethod
    def distinct_user_entries(user_entries):
        distinct_user_entries = list()
        distinct_user_entries_dn = set()
        for user_entry in user_entries:
            if user_entry.entry_dn in distinct_user_entries_dn:
                continue
            distinct_user_entries_dn.add(user_entry.entry_dn)
            distinct_user_entries.append(user_entry)
        return distinct_user_entries

    @timeit
    def search_user_entries(
        self, search_users: list[str] | None = None, search_value: str | None = None,
    ) -> list[Entry]:
        logger.info("Search user entries")
        self.search_users = search_users
        self.search_value = search_value
        user_entries = list()
        deadline = time.monotonic() + settings.AUTH_LDAP_SEARCH_TIMEOUT
        search_ous = str(self.config.search_ou).split('|')
        for search_ou in search_ous:
            search_ou = search_ou.strip()
            logger.info("Search user entries ou: {}".format(search_ou))
            cookie = None
            while True:
                # A partial directory snapshot must never be used for strict sync.
                if time.monotonic() >= deadline:
                    raise LDAPSocketReceiveError('LDAP paged search timed out')
                self.search_user_entries_ou(search_ou, cookie)
                user_entries.extend(self.connection.entries)
                cookie = self.paged_cookie()
                if not cookie:
                    break
        user_entries = self.distinct_user_entries(user_entries)
        return user_entries

    @staticmethod
    def _member_of(entry: Entry) -> list[str]:
        values = entry.memberOf.values
        if any(not isinstance(dn, str) or not dn.strip() for dn in values):
            raise LDAPUserGroupMappingError(_('Invalid LDAP group membership'))
        return values

    def _check_empty_memberships(self, dns: list[str], deadline: float) -> None:
        # AD also omits memberOf when access is denied. Check the other side of the membership.
        domains: dict[str, list[str]] = defaultdict(list)
        for dn in dns:
            domain = ','.join(f'{k}={v}' for k, v, _ in parse_dn(dn) if k.lower() == 'dc')
            if domain:
                domains[domain].append(dn)
        for domain, members in domains.items():
            for batch in batched(members, 100):
                if time.monotonic() >= deadline:
                    raise LDAPSocketReceiveError('LDAP group search timed out')
                filters = ''.join(f'(member={escape_filter_chars(dn)})' for dn in batch)
                conn = self.connection
                conn.search(search_base=domain, search_filter=f'(&(objectClass=group)(|{filters}))',
                            attributes=[NO_ATTRIBUTES], size_limit=1)
                if conn.result['result'] != 0 or conn.entries:
                    raise LDAPUserGroupMappingError(_('Failed to read LDAP parent groups'))

    def _expand_nested_groups(self, users: list[dict], entries: list[Entry], deadline: float) -> None:
        # Cache only direct edges for this search. A per-user visited set handles
        # cycles and shared ancestors without leaking memberships across users.
        parents: dict[str, list[str]] = {}
        empty_memberships: list[str] = []
        for user, user_entry in zip(users, entries, strict=True):
            groups = user.get('groups')
            if not groups:
                if any(c.lower() == 'user' for c in user_entry.objectClass.values):
                    empty_memberships.append(user_entry.entry_dn)
                continue
            seen: dict[str, None] = {}
            pending = deque(groups)
            while pending:
                dn = pending.popleft()
                if dn in seen:
                    continue
                seen[dn] = None
                if dn not in parents:
                    if time.monotonic() >= deadline:
                        raise LDAPSocketReceiveError('LDAP group search timed out')
                    conn = self.connection
                    conn.search(search_base=dn, search_scope=BASE, search_filter='(objectClass=*)',
                                attributes=['objectClass', 'memberOf'])
                    if conn.result['result'] != 0 or len(conn.entries) != 1:
                        raise LDAPUserGroupMappingError(_('Failed to read LDAP parent groups'))
                    entry = conn.entries[0]
                    classes = entry.objectClass.values
                    if not classes:
                        raise LDAPUserGroupMappingError(_('Failed to read LDAP parent groups'))
                    parents[dn] = self._member_of(entry)
                    if not parents[dn] and any(c.lower() == 'group' for c in classes):
                        empty_memberships.append(dn)
                pending.extend(parents[dn])
            user['groups'] = list(seen)
        self._check_empty_memberships(empty_memberships, deadline)

    def user_entry_to_dict(self, entry: Entry) -> dict:
        user = {}
        attr_map = self.config.attr_map.items()
        for attr, mapping in attr_map:
            if attr == 'groups' and is_dn_groups_mapping(mapping):
                entry_dn = getattr(entry, 'entry_dn', None) or ''
                user[attr] = [entry_dn] if entry_dn else []
                user['status'] = ImportStatus.pending
                continue
            if attr == 'groups' and is_memberof_groups_mapping(mapping):
                if hasattr(entry, 'memberOf'):
                    user[attr] = self._member_of(entry)
                continue
            if not hasattr(entry, mapping):
                continue
            value = getattr(entry, mapping).value or ''
            if attr == 'is_active':
                if mapping.lower() == 'useraccountcontrol' and value:
                    value = int(value) & LDAP_AD_ACCOUNT_DISABLE != LDAP_AD_ACCOUNT_DISABLE
                else:
                    value = is_true(value)

            user[attr] = value.strip() if isinstance(value, str) else value
            user['status'] = ImportStatus.pending
        return user

    def user_entries_to_dict(self, user_entries):
        users = []
        for user_entry in user_entries:
            user = self.user_entry_to_dict(user_entry)
            users.append(user)
        return users

    def search_for_user_dn(self, username):
        user_entries = self.search_user_entries(search_users=[username])
        if len(user_entries) == 1:
            user_entry = user_entries[0]
            user_dn = user_entry.entry_dn
        else:
            user_dn = None
        return user_dn

    @timeit
    def search(self, search_users: list[str] | None = None, search_value: str | None = None) -> list[dict]:
        logger.info("Search ldap users")
        deadline = time.monotonic() + settings.AUTH_LDAP_SEARCH_TIMEOUT
        user_entries = self.search_user_entries(
            search_users=search_users, search_value=search_value
        )
        users = self.user_entries_to_dict(user_entries)
        if self.expand_nested_groups:
            self._expand_nested_groups(users, user_entries, deadline)
        return users


class LDAPCacheUtil(object):

    def __init__(self, category: str = User.Source.ldap.value) -> None:
        self.search_users = None
        self.search_value = None
        self.category = category
        key = f'CACHE_KEY_{self.category.upper()}_USERS'
        # Old previews never expire and may contain incomplete parent groups.
        nested_key = f'{key}_NESTED'
        self.cache_keys = [key, nested_key]
        nested = getattr(settings, f'AUTH_{self.category.upper()}_EXPAND_NESTED_GROUPS', False)
        self.cache_key_users = nested_key if nested else key

    def set_users(self, users):
        logger.info('Set ldap users to cache, count: {}'.format(len(users)))
        cache.set(self.cache_key_users, users, None)

    def get_users(self):
        users = cache.get(self.cache_key_users)
        count = users if users is None else len(users)
        logger.info('Get ldap users from cache, count: {}'.format(count))
        return users

    def delete_users(self) -> None:
        logger.info('Delete ldap users from cache')
        cache.delete_many(self.cache_keys)

    def update_after_import(self, users: list[dict], errors: list[dict], *, is_sync_all: bool) -> None:
        # Full imports already have a fresh directory snapshot, including group removals.
        # A selection must only update the status of the rows it imported.
        preview = users if is_sync_all else self.get_users()
        if preview is None:
            return
        imported = {user['username'] for user in users}
        failures = {name: error for item in errors for name, error in item.items()}
        for row in preview:
            name = row['username']
            if name in imported:
                row['status'] = {'error': failures[name]} if name in failures else ImportStatus.ok
        self.set_users(preview)

    def filter_users(self, users):
        if users is None:
            return users
        if self.search_users:
            filter_users = [
                user for user in users
                if user['username'] in self.search_users
            ]
        elif self.search_value:
            filter_users = []
            for u in users:
                search_value = self.search_value.lower()
                user_all_attr_value = [v for v in u.values() if isinstance(v, str)]
                if search_value not in ','.join(user_all_attr_value).lower():
                    continue
                filter_users.append(u)
        else:
            filter_users = users
        return filter_users

    def search(self, search_users=None, search_value=None):
        self.search_users = search_users
        self.search_value = search_value
        users = self.get_users()
        users = self.filter_users(users)
        return users


class LDAPSyncUtil(object):
    class LDAPSyncUtilException(Exception):
        pass

    CACHE_KEY_LDAP_USERS_SYNC_TASK_ERROR_MSG = 'CACHE_KEY_LDAP_USERS_SYNC_TASK_ERROR_MSG'

    CACHE_KEY_LDAP_USERS_SYNC_TASK_STATUS = 'CACHE_KEY_LDAP_USERS_SYNC_TASK_STATUS'
    TASK_STATUS_IS_RUNNING = 'RUNNING'
    TASK_STATUS_IS_OVER = 'OVER'

    def __init__(self, category=User.Source.ldap.value):
        self.server_util = LDAPServerUtil(category=category)
        self.cache_util = LDAPCacheUtil(category=category)
        self.task_error_msg = None
        self.category = category

    def clear_cache(self):
        logger.info('Clear ldap sync cache')
        self.delete_task_status()
        self.delete_task_error_msg()
        self.cache_util.delete_users()

    @property
    def task_no_start(self):
        status = self.get_task_status()
        return status is None

    @property
    def task_is_running(self):
        status = self.get_task_status()
        return status == self.TASK_STATUS_IS_RUNNING

    @property
    def task_is_over(self):
        status = self.get_task_status()
        return status == self.TASK_STATUS_IS_OVER

    def set_task_status(self, status):
        logger.info('Set task status: {}'.format(status))
        cache.set(self.CACHE_KEY_LDAP_USERS_SYNC_TASK_STATUS, status, None)

    def get_task_status(self):
        status = cache.get(self.CACHE_KEY_LDAP_USERS_SYNC_TASK_STATUS)
        logger.info('Get task status: {}'.format(status))
        return status

    def delete_task_status(self):
        logger.info('Delete task status')
        cache.delete(self.CACHE_KEY_LDAP_USERS_SYNC_TASK_STATUS)

    def set_task_error_msg(self, error_msg):
        logger.info('Set task error msg')
        cache.set(self.CACHE_KEY_LDAP_USERS_SYNC_TASK_ERROR_MSG, error_msg, None)

    def get_task_error_msg(self):
        logger.info('Get task error msg')
        error_msg = cache.get(self.CACHE_KEY_LDAP_USERS_SYNC_TASK_ERROR_MSG, '')
        return error_msg

    def delete_task_error_msg(self):
        logger.info('Delete task error msg')
        cache.delete(self.CACHE_KEY_LDAP_USERS_SYNC_TASK_ERROR_MSG)

    def sync(self):
        users = self.server_util.search()
        self.cache_util.set_users(users)

    def perform_sync(self):
        logger.info('Start perform sync ldap users from server to cache')
        try:
            ok, msg = LDAPTestUtil(category=self.category).test_config()
            if not ok:
                raise self.LDAPSyncUtilException(msg)
            self.sync()
        except Exception as e:
            error_msg = str(e)
            logger.error(error_msg)
            self.set_task_error_msg(error_msg)
        finally:
            logger.info('End perform sync ldap users from server to cache')
            close_old_connections()


class LDAPImportUtil(object):
    user_group_name_prefix = 'AD '

    def __init__(self, category=User.Source.ldap.value, is_sync_all=True):
        self.category = category
        self.is_sync_all = is_sync_all

    @staticmethod
    def get_user_email(user):
        username = user['username']
        email = user['email']
        email = construct_user_email(username, email)
        return email

    def update_or_create(self, user):
        user['email'] = self.get_user_email(user)
        if user['username'] not in ['admin']:
            user['source'] = self.category
        user.pop('status', None)
        obj, created = User.objects.update_or_create(
            username=user['username'], defaults=user
        )
        return obj, created

    def get_groups_attr_mapping(self):
        prefix = 'AUTH_LDAP' if self.category == User.Source.ldap.value else 'AUTH_LDAP_HA'
        attr_map = getattr(settings, f'{prefix}_USER_ATTR_MAP', {}) or {}
        if isinstance(attr_map, str):
            try:
                attr_map = json.loads(attr_map)
            except Exception:
                attr_map = {}
        return attr_map.get('groups', '')

    def _is_dn_groups_mapping(self):
        return is_dn_groups_mapping(self.get_groups_attr_mapping())

    def _get_memberof_group_names(self, groups: list[str]) -> list[str]:
        if not isinstance(groups, list):
            logger.error('Groups type not list')
            return []
        group_names = []
        for group in groups:
            if not group:
                continue
            if not isinstance(group, str):
                continue
            # Keep the legacy group key so upgrades retain grants on existing groups.
            group_name = group.split(',')[0].split('=')[-1]
            group_name = f'{self.user_group_name_prefix}{group_name}'.strip()
            group_names.append(group_name)
        return group_names

    def _get_dn_group_names(self, groups) -> list:
        if not isinstance(groups, list):
            logger.error('Groups type not list')
            raise LDAPUserGroupMappingError(
                _('LDAP user groups must be a list')
            )
        group_names = []
        for group in groups:
            if not group or not isinstance(group, str):
                continue
            ou_values = extract_ou_values_from_dn(group)
            group_names.append(build_ldap_ou_group_name(
                ou_values, prefix=self.user_group_name_prefix
            ))
        if not group_names:
            raise LDAPUserGroupMappingError(
                _('Failed to map LDAP user group from distinguishedName: no OU found')
            )
        return group_names

    def get_user_group_names(self, groups) -> list:
        if self._is_dn_groups_mapping():
            return self._get_dn_group_names(groups)
        return self._get_memberof_group_names(groups)

    def perform_import(
        self, users: list[dict], orgs: Sequence[Organization | None]
    ) -> tuple[list[User], list[dict], list[str]]:
        logger.info('Start perform import ldap users, count: {}'.format(len(users)))
        errors = []
        objs = []
        new_users = []
        empty_memberships: set[UUID] = set()
        group_users_mapper = defaultdict(set)
        sync_memberof = is_memberof_groups_mapping(self.get_groups_attr_mapping())
        for row in users:
            user = row.copy()
            groups = user.pop('groups', [])
            try:
                group_names = self.get_user_group_names(groups)
                obj, created = self.update_or_create(user)
                if created:
                    new_users.append(obj)
                objs.append(obj)
            except Exception as e:
                errors.append({user['username']: str(e)})
                logger.error(e)
                continue
            # ldap3 returns [] for a requested memberOf with no values. Never
            # interpret a missing mapping or a failed import as a group exit.
            if sync_memberof and row.get('groups') == []:
                empty_memberships.add(obj.pk)
            for group_name in group_names:
                group_users_mapper[group_name].add(obj)
        for org in orgs:
            self.bind_org(org, objs, group_users_mapper, empty_memberships)
        logger.info('End perform import ldap users')
        # 禁止ldap 不存在的用户的
        disable_usernames = []
        if self.strict_sync_enabled and self.is_sync_all:
            disable_usernames = self.disable_not_exist_users(users)

        if errors:
            logger.error(f"Imported {self.category.upper()} users errors: {errors}")
        else:
            logger.info(f"Imported {len(users)} {self.category.upper()} users successfully")
        return new_users, errors, disable_usernames

    @property
    def strict_sync_enabled(self):
        return getattr(settings, 'AUTH_{}_STRICT_SYNC'.format(self.category.upper()), False)

    def disable_not_exist_users(self, users):
        ldap_users = [user['username'] for user in users]
        disable_users = User.objects.filter(source=self.category, is_active=True).exclude(username__in=ldap_users).all()
        disable_usernames = disable_users.values_list('username', flat=True)
        disable_usernames = list(map(str, disable_usernames))
        disable_users.update(is_active=False)
        logger.info(f"Disable {len(disable_usernames)} {self.category.upper()} users successfully")
        return disable_usernames

    def exit_user_group(self, memberships: dict[UUID, set[UUID]]) -> None:
        # Read all previous memberships in the target organization in one query,
        # including users who no longer have any groups.
        existing = UserGroup.objects.filter(
            users__in=memberships.keys(), name__startswith=self.user_group_name_prefix
        ).values_list('id', 'users')
        removals = defaultdict(set)
        for group_id, user_id in existing:
            if group_id not in memberships[user_id]:
                removals[group_id].add(user_id)
        for group in UserGroup.objects.filter(id__in=removals.keys()):
            group.users.remove(*removals[group.pk])

    def bind_org(
        self, org: Organization | None, users: list[User],
        group_users_mapper: dict[str, set[User]], empty_memberships: set[UUID],
    ) -> None:
        if not org or org.is_root():
            return
        for user in users:
            org.add_member(user)
        with tmp_to_org(org):
            memberships: dict[UUID, set[UUID]] = {uid: set() for uid in empty_memberships}
            for group_name, members in group_users_mapper.items():
                group, _ = UserGroup.objects.get_or_create(name=group_name)
                for user in members:
                    memberships.setdefault(user.pk, set()).add(group.pk)
                group.users.add(*members)
            self.exit_user_group(memberships)


class LDAPTestUtil(object):
    class LDAPInvalidSearchOuOrFilterError(LDAPExceptionError):
        pass

    class LDAPInvalidAttributeMapError(LDAPExceptionError):
        pass

    class LDAPNotEnabledAuthError(LDAPExceptionError):
        pass

    class LDAPBeforeLoginCheckError(LDAPExceptionError):
        pass

    def __init__(self, config=None, category=User.Source.ldap.value):
        from authentication.backends.ldap import (
            LDAPAuthorizationBackend, LDAPHAAuthorizationBackend,
        )
        if isinstance(config, dict):
            self._apply_test_tls_content(config, category)
        self.config = LDAPConfig(config, category)
        self.user_entries = []
        if category == User.Source.ldap.value:
            self.backend = LDAPAuthorizationBackend()
        else:
            self.backend = LDAPHAAuthorizationBackend()

    @staticmethod
    def _apply_test_tls_content(config, category):
        prefix = 'AUTH_LDAP' if category == User.Source.ldap.value else 'AUTH_LDAP_HA'
        content_map = {}
        mapping = {
            'cacert_content': f'{prefix}_CACERT_CONTENT',
            'cert_content': f'{prefix}_CERT_CONTENT',
            'key_content': f'{prefix}_KEY_CONTENT',
        }
        for config_key, attr in mapping.items():
            value = config.get(config_key)
            if value:
                content_map[attr] = value
        if content_map:
            LDAPTLSUtil(category).sync_files(content_map=content_map)

    def _test_connection_bind(self, authentication=None, user=None, password=None):
        util = LDAPServerUtil(config=self.config)
        connection = util._open_connection(
            bind=True, user=user, password=password, authentication=authentication
        )
        return connection.bound

    # test server uri

    def _check_server_uri(self):
        if not (self.config.server_uri.startswith('ldap://') or
                self.config.server_uri.startswith('ldaps://')):
            err = _('ldap:// or ldaps:// protocol is used.')
            raise LDAPInvalidServerError(err)

    def _test_server_uri(self):
        # 这里测试 server uri 是否能连通, 不进行 bind 操作, 不需要传入 bind dn 和密码
        util = LDAPServerUtil(config=self.config)
        connection = util._open_connection(bind=False)
        connection.unbind()

    def test_server_uri(self):
        try:
            self._check_server_uri()
            self._test_server_uri()
        except LDAPSocketOpenError as e:
            error = _("Host or port is disconnected: {}").format(e)
        except LDAPSessionTerminatedByServerError as e:
            error = _('The port is not the port of the LDAP service: {}').format(e)
        except LDAPSocketReceiveError as e:
            error = _('Please add certificate: {}').format(e)
        except LDAPInvalidServerError as e:
            error = str(e)
        except Exception as e:
            error = _('Unknown error: {}').format(e)
        else:
            return
        raise LDAPInvalidServerError(error)

    # test bind dn

    def _test_bind_dn(self):
        user = self.config.bind_dn
        password = self.config.password
        ret = self._test_connection_bind(
            authentication=SIMPLE, user=user, password=password
        )
        if not ret:
            msg = _('Bind DN or Password incorrect')
            raise LDAPInvalidDnError(msg)

    def test_bind_dn(self) -> None:
        try:
            self._test_bind_dn()
        except LDAPUserNameIsMandatoryError as e:
            error = _('Please enter Bind DN: {}').format(e)
        except LDAPPasswordIsMandatoryError as e:
            error = _('Please enter Password: {}').format(e)
        except (LDAPInvalidDnError, LDAPBindError) as e:
            error = _('Please enter correct Bind DN and Password: {}').format(e)
        except Exception as e:
            error = _('Unknown error: {}').format(e)
        else:
            return
        raise LDAPBindError(error)

    # test search ou

    def _test_search_ou_and_filter(self):
        config = deepcopy(self.config)
        util = LDAPServerUtil(config=config)
        search_ous = str(self.config.search_ou).split('|')
        for search_ou in search_ous:
            util.config.search_ou = search_ou
            user_entries = util.search_user_entries()
            logger.debug('Search ou: {}, count user: {}'.format(search_ou, len(user_entries)))
            if len(user_entries) == 0:
                error = _('Invalid User OU or User search filter: {}').format(search_ou)
                raise self.LDAPInvalidSearchOuOrFilterError(error)

    def test_search_ou_and_filter(self):
        try:
            self._test_search_ou_and_filter()
        except LDAPInvalidFilterError as e:
            error = e
        except self.LDAPInvalidSearchOuOrFilterError as e:
            error = e
        except LDAPAttributeError as e:
            error = e
            raise self.LDAPInvalidAttributeMapError(error)
        except Exception as e:
            error = _('Unknown error: {}').format(e)
        else:
            return
        raise self.LDAPInvalidSearchOuOrFilterError(error)

    # test attr map

    def _test_attr_map(self):
        attr_map = self.config.attr_map
        if not isinstance(attr_map, dict):
            if not isinstance(attr_map, (str, bytes, bytearray)):
                raise self.LDAPInvalidAttributeMapError(_("LDAP User attr map is not dict"))
            attr_map = json.loads(attr_map)
            self.config.attr_map = attr_map

        should_contain_attr = {'username', 'name', 'email'}
        actually_contain_attr = set(attr_map.keys())
        result = should_contain_attr - actually_contain_attr
        if len(result) != 0:
            error = _('LDAP User attr map not include: {}').format(result)
            raise self.LDAPInvalidAttributeMapError(error)

    def test_attr_map(self):
        try:
            self._test_attr_map()
        except json.JSONDecodeError:
            error = _('LDAP User attr map is not dict')
        except self.LDAPInvalidAttributeMapError as e:
            error = e
        except Exception as e:
            error = _('Unknown error: {}').format(e)
        else:
            return
        raise self.LDAPInvalidAttributeMapError(error)

    # test search

    def test_search(self):
        util = LDAPServerUtil(config=self.config)
        self.user_entries = util.search_user_entries()

    # test auth ldap enabled

    def test_enabled_auth_ldap(self):
        if not self.config.auth_ldap:
            error = _('LDAP authentication is not enabled')
            raise self.LDAPNotEnabledAuthError(error)

    # test config

    def _test_config(self):
        self.test_server_uri()
        self.test_bind_dn()
        self.test_attr_map()
        self.test_search_ou_and_filter()
        self.test_search()
        self.test_enabled_auth_ldap()

    def test_config(self):
        status = False
        try:
            self._test_config()
        except LDAPInvalidServerError as e:
            raise e
            msg = _('Error (Invalid LDAP server): {}').format(e)
        except LDAPBindError as e:
            msg = _('Error (Invalid Bind DN): {}').format(e)
        except self.LDAPInvalidAttributeMapError as e:
            msg = _('Error (Invalid LDAP User attr map): {}').format(e)
        except self.LDAPInvalidSearchOuOrFilterError as e:
            msg = _('Error (Invalid User OU or User search filter): {}').format(e)
        except self.LDAPNotEnabledAuthError as e:
            msg = _('Error (Not enabled LDAP authentication): {}').format(e)
        except Exception as e:
            msg = _('Error (Unknown): {}').format(e)
        else:
            status = True
            msg = _('Succeed: Match {} users').format(len(self.user_entries))

        if not status:
            logger.error(msg, exc_info=True)
        return status, msg

    # test login

    def _test_before_login_check(self, username, password):
        from settings.ws import CACHE_KEY_LDAP_TEST_CONFIG_TASK_STATUS
        if not cache.get(CACHE_KEY_LDAP_TEST_CONFIG_TASK_STATUS):
            self.test_config()

        ok, msg = self.backend.pre_check(username, password)
        if not ok:
            raise self.LDAPBeforeLoginCheckError(msg)

    def _test_login_auth(self, username, password):
        from authentication.backends.ldap import LDAPUser
        ldap_user = LDAPUser(self.backend, username=username.strip())
        ldap_user._authenticate_user_dn(password)
        self.backend.get_or_build_user(username, ldap_user)

    def _test_login(self, username, password):
        self._test_before_login_check(username, password)
        self._test_login_auth(username, password)

    def test_login(self, username, password):
        from authentication.backends.ldap import LDAPUser
        status = False
        try:
            self._test_login(username, password)
        except LDAPConfigurationError as e:
            msg = _('Authentication failed (configuration incorrect): {}').format(e)
        except self.LDAPBeforeLoginCheckError as e:
            msg = _('Authentication failed (before login check failed): {}').format(e)
        except LDAPUser.AuthenticationFailed as e:
            msg = _('Authentication failed (username or password incorrect): {}').format(e)
        except Exception as e:
            msg = _("Authentication failed (Unknown): {}").format(e)
        else:
            status = True
            msg = _("Authentication success: {}").format(username)

        if not status:
            logger.error(msg, exc_info=True)
        return status, msg
