from typing import Any

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from assets.models import Asset, Node
from common.serializers.fields import ObjectRelatedField
from orgs.utils import tmp_to_org
from perms.models import AssetPermission
from perms.serializers.permission import ActionChoicesField
from perms.utils.expire_soon_notice import sync_ticket_expire_soon_notice
from tickets.models import Ticket, TicketBeneficiary
from tickets.plugins.apply_asset.policy import supports_delegated_request
from tickets.plugins.apply_asset.resources import validate_protocols
from .common import AssetRequestValidationMixin
from .ticket import TicketApplySerializer

__all__ = ['ApplyAssetSerializer']


asset_or_node_help_text = _('Select at least one asset or node')
apply_help_text = _('Support fuzzy search, and display up to 10 items')


class ApplyAssetSerializer(AssetRequestValidationMixin, TicketApplySerializer):
    """Keep the rich asset form while storing its fields on the base ticket."""
    source_ticket_id = serializers.UUIDField(required=False, write_only=True)
    apply_users = serializers.ListField(
        child=serializers.UUIDField(), required=False, allow_empty=False,
        max_length=1, write_only=True, label=_('Authorized user'),
    )
    apply_assets = ObjectRelatedField(
        queryset=Asset.objects, many=True, required=False, write_only=True,
        label=_('Apply assets'), help_text=apply_help_text,
    )
    resource_description = serializers.CharField(required=False, max_length=4096, write_only=True,
                                                label=_('Purpose and resource description'))
    apply_nodes = ObjectRelatedField(
        queryset=Node.objects, many=True, required=False, write_only=True,
        label=_('Apply nodes'), help_text=apply_help_text,
    )
    apply_accounts = serializers.ListField(
        child=serializers.CharField(max_length=128), allow_empty=True, required=False,
        write_only=True, label=_('Apply accounts'),
    )
    apply_protocols = serializers.ListField(child=serializers.CharField(max_length=32), allow_empty=False,
                                          max_length=100, required=False, write_only=True, label=_('Protocols'))
    apply_actions = ActionChoicesField(required=True, allow_null=False, write_only=True, label=_('Apply actions'))
    apply_date_start = serializers.DateTimeField(write_only=True, label=_('Date start'))
    apply_date_expired = serializers.DateTimeField(write_only=True, label=_('Date expired'))
    apply_expire_soon_notice_minutes = serializers.IntegerField(
        min_value=1, required=False, allow_null=True, write_only=True,
        label=_('Expiration-soon notice minutes'),
    )
    class Meta(TicketApplySerializer.Meta):
        model = Ticket
        fields = TicketApplySerializer.Meta.fields + [
            'apply_users', 'apply_assets', 'apply_nodes', 'apply_accounts', 'apply_protocols',
            'apply_actions', 'apply_date_start', 'apply_date_expired',
            'apply_expire_soon_notice_minutes', 'resource_description', 'source_ticket_id',
        ]

    def validate_apply_nodes(self, nodes):
        return self.filter_many_to_many_field(Node, nodes)

    def validate_apply_assets(self, assets):
        return self.filter_many_to_many_field(Asset, assets)

    def validate_apply_accounts(self, accounts):
        if not accounts:
            return accounts
        return super().validate_apply_accounts(accounts)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        source_id = attrs.pop('source_ticket_id', None)
        attrs['type'] = 'apply_asset'
        attrs = super().validate(attrs)
        from tickets.workflow.approvers import available_users
        users = attrs.pop('apply_users', [attrs['applicant'].pk])
        if available_users(attrs['org_id']).filter(pk__in=users).count() != len(users):
            raise serializers.ValidationError({'apply_users': _('Select one active organization member.')})
        if users[0] != attrs['applicant'].pk:
            with tmp_to_org(attrs['org_id']):
                if not self.context['request'].user.has_perm('tickets.apply_assetforothers'):
                    raise PermissionDenied(_('You cannot apply for asset access on behalf of another user.'))
            if not supports_delegated_request(attrs['workflow'].active_version):
                raise serializers.ValidationError({
                    'workflow_id': _('Requests for another user require organization administrator approval on every path.'),
                })
        try:
            sync_ticket_expire_soon_notice(None, attrs)
        except DjangoValidationError as exc:
            field_mapping = {
                'date_expired': 'apply_date_expired',
                'expire_soon_notice_minutes': 'apply_expire_soon_notice_minutes',
            }
            raise serializers.ValidationError({
                field_mapping.get(key, key): value for key, value in exc.message_dict.items()
            }) from exc
        from tickets.plugins import get_ticket_plugin
        from tickets.workflow.resources import resource_availability, validate_description
        plugin = get_ticket_plugin('apply_asset')
        validate_description(plugin, attrs, {**self.context, 'org_id': attrs['org_id']})
        attrs['request_data'] = {
            'apply_users': [str(pk) for pk in users],
            'apply_assets': [str(pk) for pk in attrs.pop('apply_assets', [])],
            'apply_nodes': [str(pk) for pk in attrs.pop('apply_nodes', [])],
            'apply_accounts': attrs.pop('apply_accounts', []),
            'apply_actions': attrs.pop('apply_actions'),
            'apply_date_start': attrs.pop('apply_date_start').isoformat(),
            'apply_date_expired': attrs.pop('apply_date_expired').isoformat(),
            'apply_expire_soon_notice_minutes': attrs.pop('apply_expire_soon_notice_minutes', None),
        }
        if 'apply_protocols' in attrs:
            attrs['request_data']['apply_protocols'] = list(dict.fromkeys(attrs.pop('apply_protocols')))
        if attrs.get('resource_description'):
            attrs['request_data']['resource_description'] = attrs.pop('resource_description')
        if source_id:
            from tickets.plugins.apply_asset.reapply import validate_reapplication
            validate_reapplication(attrs, self.context['request'], source_id)
        elif 'apply_protocols' in attrs['request_data']:
            with tmp_to_org(attrs['org_id']):
                available = resource_availability(plugin, self.context['request'], attrs['org_id'], attrs['request_data'])
            validate_protocols(attrs['request_data']['apply_protocols'], available['available_protocols'])
        # An explicit wildcard overrides a source ticket's scope. Store it like other whole-asset requests.
        if attrs['request_data'].get('apply_protocols') == ['all']:
            del attrs['request_data']['apply_protocols']
        return attrs

    def create(self, validated_data):
        ticket = Ticket.objects.create(**validated_data)
        name = self._get_permission_name(ticket)
        with tmp_to_org(ticket.org_id):
            if AssetPermission.objects.filter(name=name).exists():
                raise serializers.ValidationError(_('Permission named `{}` already exists').format(name))
        ticket.request_data['apply_permission_name'] = name
        ticket.save(update_fields=['request_data'])
        TicketBeneficiary.objects.create(ticket=ticket, user_id=ticket.request_data['apply_users'][0])
        return ticket
