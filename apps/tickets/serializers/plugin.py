from django.utils.translation import gettext
import json

from django.utils.module_loading import import_string
from rest_framework import serializers
from rest_framework.renderers import JSONRenderer

from tickets.models import Ticket, TicketForm
from tickets.plugins import get_ticket_plugin
from tickets.workflow.definition import json_snapshot
from .ticket.ticket import TicketApplySerializer, TicketSerializer
from .ticket_form import check_form_version, form_organizations


class PluginTicketApplySerializer(TicketApplySerializer):
    """One submission envelope, with validation owned by the selected plugin."""
    type = serializers.ChoiceField(choices=[])
    request_data = serializers.JSONField(required=True)
    source_ticket_id = serializers.UUIDField(required=False, write_only=True)
    draft_id = serializers.UUIDField(required=False, write_only=True)
    draft_updated_at = serializers.DateTimeField(required=False, write_only=True)

    class Meta(TicketApplySerializer.Meta):
        fields = TicketApplySerializer.Meta.fields + ['source_ticket_id', 'draft_id', 'draft_updated_at']

    def validate(self, attrs):
        self.draft_id = attrs.pop('draft_id', None)
        self.draft_updated_at = attrs.pop('draft_updated_at', None)
        plugin = get_ticket_plugin(attrs['type'])
        if not plugin.self_service:
            raise serializers.ValidationError({'type': gettext('This ticket type is created by its business entrypoint.')})
        payload = json_snapshot(attrs.pop('request_data'))
        if not isinstance(payload, dict):
            raise serializers.ValidationError({'request_data': gettext('Request parameters must be an object.')})
        self.plugin = plugin
        if plugin.apply_serializer:
            serializer = import_string(plugin.apply_serializer)(context=self.context)
            allowed = {name for name, field in serializer.fields.items()
                       if (name.startswith('apply_') or name == 'resource_description') and not field.read_only}
            if payload.keys() - allowed:
                raise serializers.ValidationError({'request_data': gettext('Unknown request parameters.')})
            self.delegate = type(serializer)(data={**payload, **attrs}, context=self.context)
            self.delegate.is_valid(raise_exception=True)
            return dict(self.delegate.validated_data)
        source_id = attrs.pop('source_ticket_id', None)
        attrs = super().validate(attrs)
        if source_id:
            from tickets.plugins.reapply import source_ticket, source_info
            source = source_ticket(source_id, self.context['request'].user, plugin.type)
            attrs['meta'] = {'source_ticket': source_info(source)}
        with_context = {**self.context, 'org_id': attrs['org_id']}
        serializer = plugin.get_request_serializer(data=payload, context=with_context)
        if not serializer.is_valid():
            raise serializers.ValidationError({'request_data': serializer.errors})
        attrs['request_data'] = json_snapshot(json.loads(JSONRenderer().render(serializer.data)))
        if serializer.validated_data.get('resource_description'):
            attrs['request_data']['resource_description'] = serializer.validated_data['resource_description']
        return attrs

    def lock_draft(self):
        """Serialize form edits and submission before creating any ticket or workflow."""
        if self.draft_id is None:
            return None
        user = self.context['request'].user
        data = self.validated_data
        draft = TicketForm.objects.select_for_update().filter(
            pk=self.draft_id, owner=user, kind=TicketForm.Kind.draft,
            org_id=data['org_id'], type=data['type'],
        ).first()
        if not draft or draft.org_id not in form_organizations(user):
            raise serializers.ValidationError({'draft_id': gettext('This draft is no longer available.')})
        check_form_version(draft, self.draft_updated_at)
        source_id = data.get('meta', {}).get('source_ticket', {}).get('id')
        if (str(draft.source_ticket_id) if draft.source_ticket_id else None) != source_id:
            raise serializers.ValidationError({'source_ticket_id': gettext('The source ticket does not match the draft.')})
        if draft.type == 'apply_asset' and not source_id:
            from tickets.plugins.apply_asset.reapply import validate_saved_request
            validate_saved_request(data, self.context['request'])
        return draft

    def create(self, validated_data):
        if getattr(self, 'delegate', None) is not None:
            return self.delegate.create(validated_data)
        return Ticket.objects.create(**validated_data)

    def to_representation(self, instance):
        return TicketSerializer(instance, context=self.context).data
