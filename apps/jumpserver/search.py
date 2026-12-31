"""Resource definitions shared by global search, recent visits and the search editor."""
import re
from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from importlib import import_module
from typing import Any, Literal
from uuid import UUID

from django.conf import settings
from django.db.models import Count, FilteredRelation, Model, Q, QuerySet, TextChoices
from django.utils.text import Truncator, unescape_string_literal
from django.utils.translation import gettext as _

from accounts.const import SecretType
from accounts.models import Account, AccountTemplate
from acls.const import ActionChoices
from acls.models import CommandFilterACL, CommandGroup
from assets.models import Asset, MyAsset, Zone
from common.utils import is_uuid
from orgs.utils import current_org
from perms.models import AssetPermission
from perms.utils.user_perm import UserPermAssetUtil
from rbac.const import Scope
from rbac.models import RoleBinding
from users.models import User, UserGroup


def is_resource_id(keyword: str) -> bool:
    # UUID() also accepts braces, URNs and misplaced hyphens. Keep those as text.
    return is_uuid(keyword) or re.fullmatch(r'[0-9a-fA-F]{32}', keyword) is not None


def quoted_search_phrase(keyword: str) -> str | None:
    """Match a single quoted phrase using the list search's escaping rules."""
    if re.fullmatch(r'"(?:[^"\\]|\\.)*"', keyword):
        return unescape_string_literal(keyword)
    return None


def user_roles(actor: User, ids: list[UUID]) -> dict[UUID, str]:
    """Use the user list's role permissions and the current organization's bindings."""
    scopes = []
    if actor.has_perm('rbac.view_systemrolebinding'):
        scopes.append(Scope.system)
    if settings.XPACK_LICENSE_IS_VALID and actor.has_perm('rbac.view_orgrolebinding'):
        scopes.append(Scope.org)
    if not scopes:
        return {}

    bindings = RoleBinding.objects.filter(user_id__in=ids, scope__in=scopes).select_related(
        'role'
    ).only('user_id', 'role__name', 'role__builtin').order_by('scope', 'role__name', 'role_id')
    roles: dict[UUID, list[str]] = defaultdict(list)
    for binding in bindings:
        roles[binding.user_id].append(binding.role.display_name)
    return {pk: ', '.join(dict.fromkeys(names)) for pk, names in roles.items()}


def group_sizes(actor: User, ids: list[UUID]) -> dict[UUID, str]:
    groups = UserGroup.objects.filter(pk__in=ids).annotate(
        total=Count('users', filter=Q(users__is_service_account=False))
    )
    return {pk: f"{_('Users amount')} {count}" for pk, count in groups.values_list('id', 'total')}


def enabled(active: bool) -> str:
    return _('Enabled') if active else _('Disabled')


def choice_label(choices: type[TextChoices]) -> Callable[[str], str]:
    # Keep lazy translations until the request language is active.
    labels = dict(choices.choices)
    return lambda value: str(labels.get(value, value))


@dataclass(frozen=True)
class SearchResource:
    filter_limit = 8
    model: type[Model]
    # Text fields support both plain keywords and the ":" operator.
    text: tuple[str, ...]
    # Display order. Put identifying fields before free-form comments.
    summary: tuple[str, ...]
    # Models without an organization-scoped manager supply their list queryset.
    scope: Callable[[], QuerySet] | None = None
    exact: Mapping[str, str] = field(default_factory=dict)
    formats: Mapping[str, Callable[[Any], str]] = field(default_factory=dict)
    # Computed fields load once per result set, after applying the limit.
    batch: Mapping[str, Callable[[User, list[UUID]], dict[UUID, str]]] = field(default_factory=dict)

    @property
    def permission(self) -> str:
        meta = self.model._meta
        return f'{meta.app_label}.view_{meta.model_name}'

    def for_user(
        self, actor: User, *, permissions: set[str] | None = None,
        target: Literal['search', 'management', 'workbench'] = 'search',
    ) -> 'SearchResource | None':
        """Resolve the same scope for the picker, the preview and linked lists."""
        allowed = actor.has_perm if permissions is None else permissions.__contains__
        managed = allowed(self.permission)
        if target == 'management' and not managed:
            return None
        if self.model is Asset and allowed('rbac.view_workbench') and allowed('perms.view_myassets'):
            org_id = str(current_org.id)
            if any(str(org.id) == org_id for org in actor.workbench_orgs):
                return WorkbenchAssetSearch(
                    model=Asset, text=self.text, summary=self.summary, exact=self.exact,
                    actor=actor, workbench_only=target == 'workbench' or not managed,
                )
        return self if managed and target != 'workbench' else None

    def get_queryset(self) -> QuerySet:
        return self.scope() if self.scope else self.model._default_manager.all()

    def operators(self) -> dict[str, str]:
        return {**dict.fromkeys(self.text, 'icontains'), **dict.fromkeys(self.exact, 'exact'), 'id': 'exact'}

    def is_list_view(self, view: object) -> bool:
        # Match the exact management view, not sibling views of the same model
        # (personal assets, credentials, etc.). Only use registered model names.
        api = import_module(f'{self.model._meta.app_label}.api')
        return type(view) is getattr(api, f'{self.model.__name__}ViewSet', None)

    def matches(self, lookup: str, value: str, field: str | None = None) -> Q:
        condition = Q()
        for key in (field,) if field else self.text:
            condition |= Q(**{f'{key}__{lookup}': value})
        return condition

    def filter_queryset(self, queryset: QuerySet, keyword: str, filters: list[str]) -> QuerySet:
        """Apply identical predicates to a preview or an already-scoped list, without ordering."""
        if len(filters) > self.filter_limit:
            raise ValueError
        for expression in filters:
            match = re.fullmatch(r'([a-z_]+)([:=])(.+)', expression)
            if not match or '\x00' in expression:
                raise ValueError
            field, operator, raw = match.groups()
            value = raw.strip()
            if not value:
                raise ValueError
            if operator == ':' and self.operators().get(field) == 'icontains':
                queryset = queryset.filter(self.matches('icontains', value, field))
            elif operator == '=' and field == 'id':
                queryset = queryset.filter(pk=UUID(value))
            elif operator == '=' and field in self.exact:
                lookup = self.exact[field]
                queryset = queryset.filter(**{f'{lookup}__iexact': value})
            else:
                raise ValueError
        if is_resource_id(keyword):
            return queryset.filter(pk=UUID(keyword))
        phrase = quoted_search_phrase(keyword)
        if phrase is not None:
            if not phrase.strip():
                raise ValueError
            return queryset.filter(self.matches('icontains', phrase))
        # Words can match different fields, e.g. an account and its host.
        for word in keyword.split(maxsplit=7):
            queryset = queryset.filter(self.matches('icontains', word))
        return queryset

    @property
    def columns(self) -> tuple[str, ...]:
        return ('id', 'name', *(key for key in self.summary if key not in self.batch))

    def enrich(self, actor: User, rows: list[dict[str, Any]]) -> None:
        if not self.batch or not rows:
            return
        ids = [row['id'] for row in rows]
        for key, load in self.batch.items():
            values = load(actor, ids)
            for row in rows:
                row[key] = values.get(row['id'], '')

    def content(self, row: Mapping[str, Any]) -> str:
        items = []
        for key in self.summary:
            value = row[key]
            if value is None or value == '':
                continue
            render = self.formats.get(key, str)
            items.append(render(value).strip())
        items.extend(row.get('extra_summary', ()))
        unique = dict.fromkeys(item for item in items if item and item != row['name'])
        return Truncator(' · '.join(unique)).chars(120)


@dataclass(frozen=True, kw_only=True)
class WorkbenchAssetSearch(SearchResource):
    actor: User
    workbench_only: bool

    def operators(self) -> dict[str, str]:
        return {**super().operators(), 'comment': 'icontains'}

    @cached_property
    def grants(self) -> QuerySet[Asset]:
        # Reuse the live user/group and node grants for this request only.
        return UserPermAssetUtil(self.actor).get_list_assets()

    def get_queryset(self) -> QuerySet:
        return self.grants if self.workbench_only else super().get_queryset()

    def matches(self, lookup: str, value: str, field: str | None = None) -> Q:
        # "comment" is the user's note, never the inventory's internal comment.
        base = Q() if field == 'comment' else super().matches(lookup, value, field)
        if field and field not in MyAsset.custom_fields:
            return base
        personal = Q()
        for key in (field,) if field else MyAsset.custom_fields:
            personal |= Q(**{f'{key}__{lookup}': value})
        matches = MyAsset.objects.filter(personal, user=self.actor).order_by()
        if not self.workbench_only:
            # Management users can see inventory beyond their current grants.
            # Stale aliases from a revoked grant must not match those rows.
            matches = matches.filter(asset_id__in=self.grants.values('pk'))
        return base | Q(pk__in=matches.values('asset_id'))

    def enrich(self, actor: User, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        assets = self.grants.filter(pk__in=[row['id'] for row in rows]).alias(
            personal=FilteredRelation('my_assets', condition=Q(my_assets__user=actor))
        )
        details = {
            pk: (active, name, comment)
            for pk, active, name, comment in assets.values_list(
                'pk', 'is_active', 'personal__name', 'personal__comment',
            )
        }
        for row in rows:
            if self.workbench_only:
                row['workbench_only'] = True
            if row['id'] not in details:
                continue
            active, name, comment = details[row['id']]
            row['can_connect'] = active
            row['extra_summary'] = (row['name'], (comment or '').strip())
            row['name'] = name or row['name']


# The order also defines the resource picker and breaks ties between result groups.
SEARCH_RESOURCES = (
    SearchResource(
        User, ('name', 'username'), ('username', 'roles'),
        scope=User.get_queryset, batch={'roles': user_roles},
    ),
    SearchResource(
        UserGroup, ('name', 'comment'), ('member_count', 'comment'),
        batch={'member_count': group_sizes},
    ),
    SearchResource(
        Asset, ('name', 'address'), ('address', 'platform__name'),
        exact={'platform': 'platform__name'},
    ),
    SearchResource(
        Account, ('name', 'username', 'asset__name', 'asset__address'),
        ('username', 'asset__name', 'asset__address'),
    ),
    SearchResource(
        AssetPermission, ('name', 'comment'), ('is_active', 'comment'),
        formats={'is_active': enabled},
    ),
    SearchResource(
        Zone, ('name', 'comment'), ('cidrs', 'comment'),
        formats={'cidrs': lambda ranges: ', '.join(map(str, ranges))},
    ),
    SearchResource(
        AccountTemplate, ('name', 'username', 'comment'), ('username', 'secret_type', 'comment'),
        formats={'secret_type': choice_label(SecretType)},
    ),
    SearchResource(
        CommandFilterACL, ('name', 'comment'), ('action', 'priority', 'is_active', 'comment'),
        formats={
            'action': choice_label(ActionChoices),
            'priority': lambda value: f"{_('Priority')} {value}",
            'is_active': enabled,
        },
    ),
    SearchResource(
        CommandGroup, ('name', 'comment'), ('type', 'comment'),
        formats={'type': choice_label(CommandGroup.TypeChoices)},
    ),
)
