from collections.abc import Iterable
from uuid import UUID

from django.db import transaction
from django.db.models import QuerySet
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers import AdaptedBulkListSerializer, BulkModelSerializer
from common.serializers.fields import LabeledChoiceField
from common.utils import get_request_ip, pretty_string, is_uuid
from users.serializers import ServiceAccountSerializer
from .. import const
from ..models import Terminal, Status, Task, CommandStorage, ReplayStorage, AppProvider, AppletHost
from ..runtime_stats import StatSerializer


class TerminalSmallSerializer(serializers.ModelSerializer):
    class Meta:
        model = Terminal
        fields = ['id', 'name', 'type']


class TerminalListSerializer(AdaptedBulkListSerializer):
    session_counts: dict[UUID, int] | None = None
    alive: dict[UUID, bool] | None = None

    def to_representation(self, data: Iterable[Terminal]) -> list[dict]:
        self.session_counts = self.alive = None
        if isinstance(data, (list, tuple, QuerySet)):
            terminals = [item for item in data if isinstance(item, Terminal)]
            self.session_counts = Terminal.get_online_session_counts(terminals)
            self.alive = {}
            for terminal, stat, alive in Status.iter_terminal_snapshots(terminals):
                terminal.last_stat = stat
                self.alive[terminal.pk] = alive
        return super().to_representation(data)


class TerminalSerializer(BulkModelSerializer):
    session_online = serializers.SerializerMethodField(label=_('Online sessions'))
    is_alive = serializers.SerializerMethodField(label=_('Is alive'))
    is_active = serializers.BooleanField(read_only=True, label=_('Active'))
    load = LabeledChoiceField(
        read_only=True, choices=const.ComponentLoad.choices,
        label=_('Load status')
    )
    stat = StatSerializer(read_only=True, source='last_stat', label=_('Stat'))

    class Meta:
        model = Terminal
        list_serializer_class = TerminalListSerializer
        fields_mini = ['id', 'name']
        fields_small = fields_mini + [
            'type', 'remote_addr', 'session_online',
            'command_storage', 'replay_storage',
            'is_active', 'is_alive',
            'date_created', 'comment',
        ]
        fields_fk = ['load', 'stat']
        fields = fields_small + fields_fk
        read_only_fields = ['type', 'date_created']

    def get_session_online(self, obj: Terminal) -> int:
        if isinstance(self.parent, TerminalListSerializer) and self.parent.session_counts is not None:
            return self.parent.session_counts.get(obj.pk, 0)
        return obj.get_online_session_count()

    def get_is_alive(self, obj: Terminal) -> bool:
        if isinstance(self.parent, TerminalListSerializer) and self.parent.alive is not None:
            return self.parent.alive[obj.pk]
        return obj.is_alive

    @staticmethod
    def get_kwargs_may_be_uuid(value):
        kwargs = {}
        if is_uuid(value):
            kwargs['id'] = value
        else:
            kwargs['name'] = value
        return kwargs

    def validate_command_storage(self, value):
        kwargs = self.get_kwargs_may_be_uuid(value)
        storage = CommandStorage.objects.filter(**kwargs).first()
        if storage:
            return storage.name
        else:
            raise serializers.ValidationError(_('Not found'))

    def validate_replay_storage(self, value):
        kwargs = self.get_kwargs_may_be_uuid(value)
        storage = ReplayStorage.objects.filter(**kwargs).first()
        if storage:
            return storage.name
        else:
            raise serializers.ValidationError(_('Not found'))


class TaskSerializer(BulkModelSerializer):
    class Meta:
        fields = '__all__'
        model = Task
        ref_name = 'TerminalTaskSerializer'


class TerminalRegistrationSerializer(serializers.ModelSerializer):
    service_account = ServiceAccountSerializer(read_only=True)
    provider_id = serializers.UUIDField(required=False, write_only=True)
    host_id = serializers.UUIDField(required=False, write_only=True)

    class Meta:
        model = Terminal
        fields = [
            'name', 'type', 'comment', 'service_account', 'remote_addr',
            'provider_id', 'host_id',
        ]
        extra_kwargs = {
            'name': {'max_length': 1024},
            'remote_addr': {'read_only': True}
        }

    def is_valid(self, raise_exception=False):
        valid = super().is_valid(raise_exception=raise_exception)
        if not valid:
            return valid
        raw_name = self.validated_data.get('name')
        name = pretty_string(raw_name)
        self.validated_data['name'] = name
        if len(raw_name) > 128:
            self.validated_data['comment'] = raw_name
        data = {'name': name}
        kwargs = {'data': data}
        if self.instance and self.instance.user:
            kwargs['instance'] = self.instance.user
        self.service_account = ServiceAccountSerializer(**kwargs)
        valid = self.service_account.is_valid(raise_exception=True)
        return valid

    @transaction.atomic
    def create(self, validated_data):
        provider_id = validated_data.pop('provider_id', None)
        host_id = validated_data.pop('host_id', None)
        host = None
        if host_id:
            if validated_data.get('type') != const.TerminalType.tinker or provider_id:
                raise serializers.ValidationError({'host_id': _('Only Tinker can bind an applet host')})
            host = AppletHost.objects.select_for_update().filter(id=host_id).first()
            if host is None or host.terminal_id is not None:
                raise serializers.ValidationError({'host_id': _('Applet host is missing or already bound')})
        instance = super().create(validated_data)
        request = self.context.get('request')
        instance.is_accepted = True
        if request:
            instance.remote_addr = get_request_ip(request)
        sa = self.service_account.create(validated_data)
        sa.system_roles.add_role_for_terminal_type(instance.type)
        instance.user = sa
        instance.command_storage = CommandStorage.default().name
        instance.replay_storage = ReplayStorage.default().name
        instance.save()
        if host is not None:
            # This endpoint requires the bootstrap token, not a service account key.
            host.terminal = instance
            host.save(update_fields=['terminal'])
        if provider_id:
            try:
                provider = AppProvider.objects.get(id=provider_id)
            except AppProvider.DoesNotExist:
                raise serializers.ValidationError({
                    'provider_id': _('App provider not found')
                })
            provider.bind_terminal(instance)
        return instance


class ConnectMethodSerializer(serializers.Serializer):
    value = serializers.CharField(max_length=128)
    label = serializers.CharField(max_length=128)
    type = serializers.CharField(max_length=128)
    endpoint_protocol = serializers.CharField(max_length=128)
    component = serializers.CharField(max_length=128)


class EncryptedConfigSerializer(serializers.Serializer):
    secret_encrypt_key = serializers.CharField(max_length=128)
    encrypted_value = serializers.CharField(max_length=128)
