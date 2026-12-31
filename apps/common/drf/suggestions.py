"""Bounded search suggestions, evaluated only by an authorized list request."""

from collections.abc import Callable
from typing import Any

from django.db.models import Case, Q, QuerySet, When
from django.utils.translation import gettext
from rest_framework.mixins import ListModelMixin
from rest_framework.request import Request
from rest_framework.response import Response


def is_option_request(request: Request) -> bool:
    params = request.query_params
    return (
        request.method == 'GET' and bool(params.get('name_options'))
        and 'tree_view' not in params and params.get('format') not in ('csv', 'xlsx')
    )


def option_limit(request: Request) -> int:
    try:
        return min(10, max(1, int(request.query_params.get('limit', 10))))
    except (TypeError, ValueError):
        return 10


def option_search(request: Request) -> str:
    return request.query_params.get('option_search', '').strip()


def text_options(queryset: QuerySet, request: Request, column: str, key: str) -> list[dict[str, str]]:
    # Column paths are supplied by the server, never by the fields query parameter.
    values = queryset.exclude(**{column: ''}).exclude(**{f'{column}__isnull': True})
    keyword = option_search(request)
    if keyword:
        values = values.filter(**{f'{column}__icontains': keyword})
    rows = values.order_by(column).values_list(column, flat=True).distinct()[:option_limit(request)]
    return [{key: value} for value in rows]


# Only public, searchable identifiers may be projected. In particular neither
# "fields" nor a client-supplied ORM path can expand these projections.
_NAME = ('name',)
_ASSET = ('name', 'address')
COLUMNS: dict[str, tuple[str, ...]] = {
    **dict.fromkeys((
        'users.UserGroup', 'assets.Zone', 'assets.Platform', 'rbac.Role', 'orgs.Organization',
        'accounts.IntegrationApplication', 'accounts.ApplicationCredential', 'perms.AssetPermission',
        'accounts.BackupAccountAutomation', 'accounts.ChangeSecretAutomation', 'accounts.CheckAccountAutomation',
        'accounts.GatherAccountsAutomation', 'accounts.PushAccountAutomation', 'accounts.VerifyAccountAutomation',
        'assets.BaseAutomation', 'assets.PingAutomation', 'terminal.Terminal', 'terminal.ReplayStorage',
        'terminal.CommandStorage', 'terminal.Endpoint', 'terminal.EndpointRule', 'terminal.Applet',
        'terminal.VirtualApp', 'ops.JobTemplate', 'ops.Script', 'ops.Project', 'ops.CeleryTask',
        'ops.CeleryTaskExecution', 'authentication.SSHKey', 'xpack.Strategy',
        'acls.LoginACL', 'acls.LoginAssetACL', 'acls.CommandFilterACL', 'acls.ClipboardACL',
        'acls.CommandGroup', 'acls.ConnectMethodACL', 'acls.DataMaskingRule', 'notifications.Webhook',
    ), _NAME),
    **dict.fromkeys((
        'assets.Asset', 'assets.Gateway', 'assets.Host', 'assets.Device', 'assets.Database',
        'assets.Web', 'assets.Cloud', 'assets.GPT', 'assets.DirectoryService', 'assets.Custom', 'terminal.AppletHost',
    ), _ASSET),
    'users.User': ('name', 'username'),
    'accounts.Account': ('name', 'username'),
    'accounts.AccountTemplate': ('name', 'username'),
    'accounts.GatheredAccount': ('username',),
    'assets.Node': ('value',),
    'labels.Label': ('name', 'value'),
    'terminal.AppProvider': ('name', 'address'),
    'authentication.ConnectionToken': ('user_display', 'asset_display'),
    'terminal.Session': ('user', 'asset', 'account'),
}


def _role_options(queryset: QuerySet, request: Request) -> list[dict[str, str]]:
    from rbac.builtin import BuiltinRole

    keyword = option_search(request)
    if keyword:
        # Translated names aren't stored in SQL. Only the built-ins are translated.
        names = [
            role.name for role in BuiltinRole.get_roles().values()
            if keyword.casefold() in gettext(role.name).casefold()
        ]
        queryset = queryset.filter(Q(name__icontains=keyword) | Q(builtin=True, name__in=names))
    rows = queryset.order_by('-builtin', 'name').values_list('name', 'builtin').distinct()
    return [
        {'name': name, 'display_name': gettext(name) if builtin else name}
        for name, builtin in rows[:option_limit(request)]
    ]


def _platform_options(queryset: QuerySet, request: Request, column: str) -> list[dict[str, Any]]:
    keyword = option_search(request)
    if keyword:
        queryset = queryset.filter(name__icontains=keyword)
    common = ('Linux', 'Windows', 'MySQL', 'Oracle', 'SQLServer', 'PostgreSQL', 'MongoDB', 'Redis')
    priority = Case(*(When(name=name, then=i) for i, name in enumerate(common)), default=len(common))
    fields = ('id', 'name') if column == 'id' else _NAME
    return list(queryset.order_by(priority, 'name').values(*fields)[:option_limit(request)])


class SuggestionListMixin(ListModelMixin):
    """Opt in only on existing list views. Use their original list RBAC and scope."""

    get_queryset: Callable[[], QuerySet]
    filter_queryset: Callable[[QuerySet], QuerySet | list]

    def list(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        if not is_option_request(request):
            return super().list(request, *args, **kwargs)

        return self.list_options(request)

    def list_options(self, request: Request) -> Response:
        # Views sharing a model may have very different read permissions.
        # Require a declared filter on *this* list as well as a public column.
        meta = getattr(getattr(self, 'filterset_class', None), 'Meta', None)
        fields = getattr(meta, 'fields', None) or getattr(self, 'filterset_fields', ())
        key = request.query_params['name_options']
        search_field = 'name' if key == 'id' else key
        if not fields or search_field not in fields:
            return Response({'results': []})
        queryset = self.get_queryset()
        if not isinstance(queryset, QuerySet):
            return Response({'results': []})
        model = queryset.model._meta.label
        if key not in COLUMNS.get(model, ()) and not (model == 'assets.Platform' and key == 'id'):
            return Response({'results': []})

        # No paginator count, serializer, eager relations or default list slice.
        self.page_no_limit = True
        self.project_options = True
        queryset = self.filter_queryset(queryset)
        if not isinstance(queryset, QuerySet):
            return Response({'results': []})
        if model == 'rbac.Role':
            rows = _role_options(queryset, request)
        elif model == 'assets.Platform':
            rows = _platform_options(queryset, request, key)
        elif model == 'terminal.AppProvider' and key == 'address':
            rows = text_options(queryset, request, 'host__address', 'address')
        else:
            rows = text_options(queryset, request, key, key)
        return Response({'results': rows})
