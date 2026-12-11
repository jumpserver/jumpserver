# coding: utf-8
#

from importlib import import_module as _import_module
from typing import Any as _Any, TYPE_CHECKING as _TYPE_CHECKING

from .common import *
from .db import *

if _TYPE_CHECKING:
    from .ldap import *

_LDAP_NAMES = (
    'LDAPConfig', 'LDAPServerUtil', 'LDAPCacheUtil', 'LDAPImportUtil',
    'LDAPSyncUtil', 'LDAP_USE_CACHE_FLAGS', 'LDAPTestUtil',
    'LDAPUserGroupMappingError', 'is_dn_groups_mapping',
    'extract_ou_values_from_dn', 'build_ldap_ou_group_name',
)
__all__ = [name for name in globals() if not name.startswith('_')] + ['ldap', *_LDAP_NAMES]


def __getattr__(name: str) -> _Any:
    if name == 'ldap':
        return _import_module('.ldap', __name__)
    if name in _LDAP_NAMES:
        value = getattr(_import_module('.ldap', __name__), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
