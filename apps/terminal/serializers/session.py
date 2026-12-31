from itertools import batched
from uuid import UUID

from django.conf import settings
from django.core.cache import cache
from django.db.models import QuerySet
from django.utils import translation
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from accounts.const import AliasAccount, ChangeSecretAccountStatus, SecretStrategy
from accounts.models import Account
from accounts.tasks import change_secret_accounts_to_assets_task
from accounts.utils import account_secret_task_status
from acls.models import LoginAssetACL
from assets.models import Asset
from common.const.choices import Language
from common.serializers.fields import LabeledChoiceField
from common.utils import pretty_string, get_logger
from notifications.webhooks import triggers
from orgs.mixins.serializers import BulkOrgResourceModelSerializer
from orgs.utils import tmp_to_org
from terminal.session_lifecycle import lifecycle_events_map
from users.models import User
from .terminal import TerminalSmallSerializer
from ..const import SessionType, SessionErrorReason, LoginFrom
from ..models import Session

logger = get_logger(__file__)

__all__ = [
    'SessionSerializer', 'SessionDisplaySerializer', 'SessionCommandAmountSerializer',
    'ReplaySerializer', 'SessionJoinValidateSerializer',
    'SessionLifecycleLogSerializer'
]


class SessionSerializer(BulkOrgResourceModelSerializer):
    token_id = serializers.CharField(required=False, allow_null=True, allow_blank=True, write_only=True)
    org_id = serializers.CharField(allow_blank=True)
    protocol = serializers.CharField(max_length=128, label=_("Protocol"))
    type = LabeledChoiceField(
        choices=SessionType.choices, label=_("Type"), default=SessionType.normal
    )
    can_replay = serializers.BooleanField(read_only=True, label=_("Can replay"))
    can_join = serializers.BooleanField(read_only=True, label=_("Can join"))
    is_locked = serializers.SerializerMethodField()
    can_terminate = serializers.BooleanField(read_only=True, label=_("Can terminate"))
    command_amount = serializers.IntegerField(read_only=True, allow_null=True, label=_('Command amount'))
    asset = serializers.CharField(label=_("Asset"), style={'base_template': 'textarea.html'})
    error_reason = LabeledChoiceField(
        choices=SessionErrorReason.choices, label=_("Error reason"),
        required=False, allow_blank=True
    )

    class Meta:
        model = Session
        read_only_fields = ['has_command']
        fields_mini = ["id"]
        fields_small = fields_mini + [
            "user", "asset", "user_id", "asset_id", 'account', 'account_id',
            "protocol", 'type', "login_from", "remote_addr",
            "is_success", "is_finished", "has_replay", "has_command",
            "date_start", "date_end", "duration", "comment", "terminal_display", "is_locked",
            'command_amount', 'error_reason', 'replay_size',
        ]
        fields_fk = ["terminal", ]
        fields_custom = ["can_replay", "can_join", "can_terminate"]
        fields = fields_small + fields_fk + fields_custom + ['token_id']
        extra_kwargs = {
            "duration": {'label': _('Duration')},
            "protocol": {'label': _('Protocol')},
            'user_id': {'label': _('User ID')},
            'asset_id': {'label': _('Asset ID')},
            'login_from_display': {'label': _('Login from display')},
            'is_success': {'label': _('Is success')},
            'can_replay': {'label': _('Can replay')},
            'can_join': {'label': _('Can join')},
            'terminal': {'label': _('Terminal')},
            'is_finished': {'label': _('Is finished')},
            'can_terminate': {'label': _('Can terminate')},
            'terminal_display': {'label': _('Terminal display')},
        }

    @cached_property
    def _page_locks(self) -> dict[UUID, bool]:
        rows = self.parent.instance if isinstance(self.parent, serializers.ListSerializer) else None
        if not isinstance(rows, (list, tuple, QuerySet)):
            return {}
        locks = {}
        active = (row.pk for row in rows if isinstance(row, Session) and not row.is_finished)
        for batch in batched(active, 500):
            keys = {pk: Session.LOCK_CACHE_KEY_PREFIX.format(pk) for pk in batch}
            values = cache.get_many(list(keys.values()))
            locks.update((pk, bool(values.get(key))) for pk, key in keys.items())
        return locks

    def get_is_locked(self, obj: Session) -> bool:
        if obj.is_finished:
            return False
        if obj.pk in self._page_locks:
            return self._page_locks[obj.pk]
        return obj.is_locked

    def get_fields(self) -> dict:
        fields = super().get_fields()
        request = self.context.get('request')
        if request and request.method == 'PATCH':
            fields['command_amount'] = serializers.IntegerField(
                source='cmd_amount', required=False, write_only=True, min_value=0, max_value=2**31 - 1,
            )
        elif request and request.method != 'GET':
            fields.pop("command_amount", None)
        return fields

    def validate(self, attrs: dict) -> dict:
        if 'cmd_amount' not in attrs:
            return attrs
        user = self.context['request'].user
        session = self.instance
        if not user.is_service_account or not isinstance(session, Session):
            raise PermissionDenied()
        terminal = session.terminal
        if not terminal or terminal.is_deleted or terminal.user_id != user.pk:
            raise PermissionDenied()
        if attrs.keys() != {'cmd_amount'} and not attrs.get('is_finished', session.is_finished):
            raise serializers.ValidationError({'command_amount': _('Session is not finished')})
        return attrs

    def validate_asset(self, value):
        max_length = self.Meta.model.asset.field.max_length
        value = pretty_string(value, max_length=max_length)
        return value

    @staticmethod
    def validate_token_id(value):
        # Older components serialize their unset token ID as an empty string.
        return serializers.UUIDField().run_validation(value) if value else None

    @staticmethod
    def get_valid_instance(model_cls, instance_id, field_name, error_message, validation_attr='is_active'):
        if instance_id is None:
            raise serializers.ValidationError({field_name: _('This field is required.')})
        instance = model_cls.objects.filter(id=instance_id).first()
        if not instance or not getattr(instance, validation_attr, False):
            raise serializers.ValidationError({field_name: error_message})
        return instance

    @staticmethod
    def enqueue_change_secret_task(instance):
        asset = Asset.objects.filter(id=instance.asset_id).first()
        user = User.objects.filter(id=instance.user_id).first()
        if not asset or not user:
            logger.warning(
                f"Invalid asset or user for change secret task: asset={instance.asset}, user={instance.user}"
            )
            return
        kwargs = {'user': user, 'asset': asset}
        account_id = instance.account_id

        try:
            account = Account.objects.get(id=account_id)
            kwargs['account'] = account
        except Account.DoesNotExist:
            logger.warning(f"Account with id {account_id} does not exist for change secret task.")
            return

        if not account.secret_reset or not account.is_active:
            logger.warning(
                f"Account secret reset is not enabled or account is inactive: account={account}"
            )
            return

        acls = LoginAssetACL.filter_queryset(**kwargs)
        acl = LoginAssetACL.get_match_rule_acls(user, instance.remote_addr, acls)
        if not acl:
            return
        if not acl.enabled('change_secret_enabled'):
            return

        manager = account_secret_task_status
        manager.set_status(account.id, ChangeSecretAccountStatus.QUEUED, use_add=True)
        if manager.is_debounced():
            snapshot = {
                'check_conn_after_change': False,
                'secret_strategy': SecretStrategy.random,
            }
            change_secret_accounts_to_assets_task.apply_async(
                args=[[]],  # Pass an empty list as account_ids
                kwargs={
                    'snapshot': snapshot,
                    'trigger': 'delay',
                },
                countdown=manager.delayed_task_countdown,
            )

    @staticmethod
    def get_connection_reason(token_id, validated_data, user, asset, *, verify_account=False):
        from authentication.models import ConnectionToken

        with tmp_to_org(asset.org_id):
            token = ConnectionToken.objects.filter(pk=token_id).first()
            invalid = serializers.ValidationError({'token_id': _('Connection token does not match this session.')})
            if not token or any((
                    str(token.user_id) != str(user.pk),
                    str(token.asset_id) != str(asset.pk),
                    str(token.org_id) != str(validated_data.get('org_id')),
                    validated_data.get('protocol') not in (
                        (token.protocol, 'sftp') if token.protocol == 'ssh' else (token.protocol,)
                    ),
            )):
                raise invalid
            reason = (token.acl_context or {}).get('reason') or token.comment or ''
            if not reason and not verify_account:
                return ''
            # A one-time token is normally expired before the component creates
            # its session. Bind the audit reason without rechecking its expiry
            # or releasing credentials a second time.
            account = None
            if token.account == AliasAccount.USER:
                account = asset.all_valid_accounts.filter(username=user.username).first()
            elif not token.account.startswith('@'):
                account = token.get_asset_accounts_by_alias(asset, token.account)
            if account:
                if str(account.pk) != str(validated_data.get('account_id')):
                    raise invalid
            elif token.account in (AliasAccount.INPUT, AliasAccount.USER, AliasAccount.ANON):
                # Virtual account IDs are freshly generated on credential reads.
                # Match the exact display emitted to components instead.
                username = {
                    AliasAccount.INPUT: token.input_username,
                    AliasAccount.USER: user.username,
                    AliasAccount.ANON: AliasAccount.ANON.value,
                }[token.account]
                account = Account(name=AliasAccount(token.account).label, username=username)
                account.alias = token.account
                token.set_ad_domain_if_need(account)
                displays = {f'{account.name}({account.full_username})'}
                # Credential retrieval and session creation can use different
                # request languages. Compare whole translated displays, never a
                # suffix that could confuse usernames containing parentheses.
                for language in Language.values:
                    with translation.override(language):
                        displays.add(f'{account.name}({account.full_username})')
                if validated_data.get('account') not in displays:
                    raise invalid
            else:
                raise invalid
            return reason

    def create(self, validated_data: dict) -> Session:
        token_id = validated_data.pop('token_id', None)
        user_id = validated_data.get('user_id')
        asset_id = validated_data.get('asset_id')

        user = self.get_valid_instance(
            User,
            user_id,
            'user_id',
            _('No user or invalid user'),
            validation_attr='is_valid'
        )

        asset = self.get_valid_instance(
            Asset,
            asset_id,
            'asset_id',
            _('No asset or invalid asset')
        )

        validated_data['user'] = str(user)
        # A component may exit before its first heartbeat, including for an empty session.
        validated_data['cmd_amount'] = 0
        # web 资产 url 太长，超出限制
        validated_data['asset'] = str(asset)[:128]
        if token_id:
            reason = self.get_connection_reason(token_id, validated_data, user, asset)
            if reason:
                comment = validated_data.get('comment') or ''
                # Preserve component metadata (for example the selected applet),
                # while the connection reason always comes from its own token.
                validated_data['comment'] = reason if not comment or comment == reason else '{}\n\n{}: {}'.format(
                    reason, _('Comment'), comment,
                )
        instance = super().create(validated_data)
        if token_id:
            from terminal.models import AgentAction
            from terminal.agent_service import check_handoff_authority
            from django.utils import timezone
            # The existing token/session validation above proves owner, asset,
            # account and protocol before associating this human handoff.
            action = (
                AgentAction.objects.select_for_update()
                .filter(interactive_token_id=token_id)
                .first()
            )
            if action:
                check_handoff_authority(action.session)
                pending = action.status in ('dispatching', 'awaiting_input')
                # The terminal's file panel opens its own SFTP connection with
                # the same token. It must not consume or replace the handoff.
                file_connection = (
                    instance.protocol == 'sftp' and action.interactive_token.protocol == 'ssh'
                )
                completed_files = (
                    file_connection
                    and action.status == 'succeeded'
                    and action.interactive_session_id
                    and not action.interactive_session.is_finished
                    and action.interactive_session.terminal_id == instance.terminal_id
                )
                if (not pending and not completed_files) or action.cancel_requested:
                    raise serializers.ValidationError(
                        {'token_id': _('Agent terminal handoff is no longer available.')}
                    )
                self.get_connection_reason(
                    token_id, validated_data, user, asset, verify_account=True
                )
                instance.login_from = LoginFrom.AH
                instance.save(update_fields=['login_from'])
                if not file_connection:
                    action.interactive_session = instance
                    action.status, action.date_finished = 'succeeded', timezone.now()
                    action.result = {
                        'terminal_session_id': str(instance.id),
                        'handoff_completed': True,
                    }
                    action.save(
                        update_fields=['interactive_session', 'status', 'date_finished', 'result']
                    )
        triggers.session_started(instance)
        return instance

    def update(self, instance: Session, validated_data: dict) -> Session:
        validated_data.pop('token_id', None)
        if 'cmd_amount' in validated_data:
            amount = validated_data['cmd_amount']
            # Recovery can arrive before or after orphan cleanup. Never change
            # liveness, repeat finish signals or overwrite the cleanup time.
            if validated_data.keys() == {'cmd_amount'} or (
                    instance.is_finished and validated_data.keys() <= {'is_finished', 'date_end', 'cmd_amount'}
            ):
                if amount > instance.cmd_amount:
                    Session.objects.filter(pk=instance.pk, cmd_amount__lt=amount).update(
                        cmd_amount=amount, has_command=amount > 0,
                    )
                    instance.cmd_amount, instance.has_command = amount, amount > 0
                return instance
            # A delayed retry must not replace a newer total with a smaller one.
            validated_data['cmd_amount'] = max(instance.cmd_amount, amount)
            validated_data['has_command'] = validated_data['cmd_amount'] > 0
        # Components initially mark a replay as unsupported until upload completes.
        if (
                validated_data.get('has_replay') is True and
                instance.error_reason == SessionErrorReason.replay_unsupported and
                'error_reason' not in validated_data
        ):
            validated_data['error_reason'] = ''
        is_finished = validated_data.get('is_finished')
        if (
                instance.protocol not in ('vnc', 'svnc') and
                settings.XPACK_LICENSE_IS_VALID and
                settings.CHANGE_SECRET_AFTER_SESSION_END and
                is_finished and not instance.is_finished and instance.is_success
        ):
            self.enqueue_change_secret_task(instance)
        finishing = bool(is_finished) and not instance.is_finished
        instance = super().update(instance, validated_data)
        if finishing:
            triggers.session_finished(instance)
        return instance


class SessionDisplaySerializer(SessionSerializer):
    terminal = TerminalSmallSerializer(read_only=True, label=_('Terminal'))


class SessionCommandAmountSerializer(serializers.Serializer):
    previous_command_amount = serializers.IntegerField(allow_null=True, read_only=True)
    command_amount = serializers.IntegerField(read_only=True)
    has_command = serializers.BooleanField(read_only=True)


class ReplaySerializer(serializers.Serializer):
    file = serializers.FileField(allow_empty_file=True)
    version = serializers.IntegerField(write_only=True, required=False, min_value=2, max_value=5)


class SessionJoinValidateSerializer(serializers.Serializer):
    user_id = serializers.UUIDField()
    session_id = serializers.UUIDField()


class SessionLifecycleLogSerializer(serializers.Serializer):
    event = serializers.ChoiceField(choices=list(lifecycle_events_map.keys()))
    reason = serializers.CharField(required=False)
    user = serializers.CharField(required=False)
