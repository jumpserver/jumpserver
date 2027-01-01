from django.db.models import QuerySet
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_filters import rest_framework as filters
from rest_framework.exceptions import ValidationError

from common.drf.filters import BaseFilterSet, LookupFilterBackend
from orgs.utils import filter_org_queryset
from terminal.const import AgentActionKind, AgentActionStatus, AgentSessionStatus, RiskLevelChoices
from terminal.models import AgentAction, AgentSession, Command, CommandStorage, Session


class AgentAuditFilterBackend(LookupFilterBackend):
    def resolve_model_field(self, model, field_path, queryset=None):
        field = super().resolve_model_field(model, field_path, queryset)
        annotation = getattr(getattr(queryset, 'query', None), 'annotations', {}).get(field_path)
        return field if field is not None else getattr(annotation, 'output_field', None)


class AgentAuditFilterSet(BaseFilterSet):
    user_id = filters.UUIDFilter(label=_('User ID'))
    asset_id = filters.CharFilter(lookup_expr='iexact', label=_('Asset ID'))
    account = filters.CharFilter(lookup_expr='icontains', label=_('Account'))
    protocol = filters.CharFilter(max_length=16, label=_('Protocol'))


class AgentSessionAuditFilterSet(AgentAuditFilterSet):
    user_display = filters.CharFilter(lookup_expr='iexact', label=_('User'))
    asset_name = filters.CharFilter(lookup_expr='iexact', label=_('Asset name'))
    asset_address = filters.CharFilter(lookup_expr='iexact', label=_('Asset address'))
    account_name = filters.CharFilter(lookup_expr='iexact', label=_('Account name'))
    status = filters.ChoiceFilter(choices=AgentSessionStatus.choices, label=_('Status'))
    client_id = filters.CharFilter(lookup_expr='iexact', label=_('Client ID'))

    class Meta:
        model = AgentSession
        fields = [
            'id', 'user_display', 'user_id', 'asset_name', 'asset_address', 'asset_id',
            'account_name', 'status', 'protocol', 'client_id', 'account',
        ]


class AgentActionAuditFilterSet(AgentAuditFilterSet):
    user_display = filters.CharFilter(lookup_expr='icontains', label=_('User'))
    client_id = filters.CharFilter(lookup_expr='icontains', label=_('Client ID'))
    kind = filters.ChoiceFilter(choices=AgentActionKind.choices, label=_('Operation'))
    status = filters.ChoiceFilter(choices=AgentActionStatus.choices, label=_('Status'))
    session_id = filters.UUIDFilter(label=_('Session ID'))
    command = filters.CharFilter(
        method='filter_command', label=_('Command'), max_length=4096, strip=False,
    )

    def filter_command(
        self, queryset: QuerySet[AgentAction], name: str, value: str,
    ) -> QuerySet[AgentAction]:
        if not self.form.cleaned_data.get('session_id'):
            raise ValidationError({'session_id': _('This field is required.')})
        if self.request is not None and len(self.request.GET.getlist('session_id')) > 1:
            raise ValidationError({'session_id': _('Invalid value.')})
        return queryset.filter(
            kind=AgentActionKind.execute_command, request__command__icontains=value,
        )

    class Meta:
        model = AgentAction
        fields = [
            'id', 'user_id', 'user_display', 'status', 'client_id', 'asset_id',
            'account', 'protocol', 'kind', 'session_id', 'command',
        ]
        fields_operator = {'command': ('icontains',)}


class CommandFilter(BaseFilterSet):
    days = filters.NumberFilter(
        method='filter_days', label=_('Created days')
    )
    days__lt = filters.NumberFilter(
        method='filter_days', label=_('Created days less than')
    )
    id = filters.UUIDFilter(
        method='filter_exact', label=_('Command ID')
    )
    date_from = filters.DateTimeFilter(
        method='do_nothing', label=_('Date from')
    )
    date_to = filters.DateTimeFilter(method='do_nothing', label=_('Date to'))
    session_id = filters.CharFilter(
        field_name='session', label=_('Session ID')
    )
    command_storage_id = filters.UUIDFilter(
        method='do_nothing', label=_('Command storage ID')
    )
    user = filters.CharFilter(
        method='filter_startswith', label=_('User name')
    )
    input = filters.CharFilter(
        method='filter_icontains', label=_('Command')
    )
    asset = filters.CharFilter(
        method='filter_icontains', label=_('Asset name')
    )
    asset_id = filters.UUIDFilter(
        method='filter_by_asset_id', label=_('Asset ID')
    )
    account = filters.CharFilter(
        method='filter_exact', label=_('Account name')
    )
    session = filters.CharFilter(
        method='filter_exact', label=_('Session ID')
    )
    risk_level = filters.ChoiceFilter(
        method='filter_exact', choices=RiskLevelChoices.choices,
        label=_('Risk level')
    )

    class Meta:
        model = Command
        fields = [
            'id', 'user', 'asset', 'asset_id', 'account', 'input',
            'risk_level', 'session',
        ]
        fields_operator = {
            'id': ('exact',),
            'user': ('startswith',),
            'asset': ('icontains',),
            'asset_id': ('exact',),
            'account': ('exact',),
            'input': ('icontains',),
            'session': ('exact',),
        }

    @staticmethod
    def filter_exact(queryset, name, value):
        return queryset.filter(**{name: value})

    @staticmethod
    def filter_startswith(queryset, name, value):
        return queryset.filter(**{f'{name}__startswith': value})

    @staticmethod
    def filter_icontains(queryset, name, value):
        return queryset.filter(**{f'{name}__icontains': value})

    def do_nothing(self, queryset, name, value):
        return queryset

    @staticmethod
    def filter_days(queryset, name, value):
        try:
            value = int(value)
        except (TypeError, ValueError):
            return queryset.none()
        timestamp = (
            timezone.now() - timezone.timedelta(days=value)
        ).timestamp()
        lookup = 'timestamp__gte' if name == 'days' else 'timestamp__lt'
        return queryset.filter(**{lookup: timestamp})

    @property
    def qs(self):
        qs = super().qs
        qs = filter_org_queryset(qs)
        qs = self.filter_by_timestamp(qs)
        return qs

    def filter_by_timestamp(self, qs: QuerySet):
        date_from = self.form.cleaned_data.get('date_from')
        date_to = self.form.cleaned_data.get('date_to')

        _filters = {}
        if date_from:
            date_from = date_from.timestamp()
            _filters['timestamp__gte'] = date_from

        if date_to:
            date_to = date_to.timestamp()
            _filters['timestamp__lte'] = date_to

        qs = qs.filter(**_filters)
        return qs

    def filter_by_asset_id(self, queryset, name, value):
        asset_id = self.form.cleaned_data.get('asset_id')
        filters = {}
        if asset_id:
            session_ids = Session.objects.filter(asset_id=asset_id).values_list('id', flat=True)
            filters['session__in'] = list(session_ids)
        queryset = queryset.filter(**filters)
        return queryset


class CommandStorageFilter(filters.FilterSet):
    real = filters.BooleanFilter(
        method='filter_real', label=_('Exclude null storage'),
        help_text=_('Hide the built-in null storage, which does not save commands.'),
    )

    class Meta:
        model = CommandStorage
        fields = ['real', 'name', 'type', 'is_default']

    def filter_real(self, queryset, name, value):
        if value:
            queryset = queryset.exclude(name='null')
        return queryset
