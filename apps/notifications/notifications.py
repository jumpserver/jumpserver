import textwrap
from collections.abc import Sequence
from itertools import chain
from typing import TYPE_CHECKING, Any
from uuid import UUID

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.utils.functional import Promise
from django.utils.translation import gettext, gettext_lazy as _

from common.utils import get_logger, lazyproperty, convert_html_to_markdown, convert_html_to_text
from common.utils.timezone import utc_now
from notifications.backends import BACKEND
from ops.celery.task_logging import TaskLog
from settings.utils import get_login_title
from users.models import User
from users.utils import activate_user_language
from .models import SystemMsgSubscription, UserMsgSubscription

if TYPE_CHECKING:
    from .models import Webhook

__all__ = ('SystemMessage', 'UserMessage', 'system_msgs', 'Message')

StrOrPromise = str | Promise
system_msgs = []
user_msgs = []
logger = get_logger(__name__)


class MessageType(type):
    def __new__(cls, name, bases, attrs: dict):
        clz = type.__new__(cls, name, bases, attrs)

        if 'message_type_label' in attrs \
                and 'category' in attrs \
                and 'category_label' in attrs:
            message_type = clz.get_message_type()

            msg = {
                'message_type': message_type,
                'message_type_label': attrs['message_type_label'],
                'category': attrs['category'],
                'category_label': attrs['category_label'],
            }
            if issubclass(clz, SystemMessage):
                system_msgs.append(msg)
            elif issubclass(clz, UserMessage):
                user_msgs.append(msg)

        return clz


@shared_task(
    verbose_name=_('Publish the station message'),
    description=_(
        """This task needs to be executed for sending internal messages for system alerts, 
        work orders, and other notifications"""
    )
)
def publish_task(receive_user_ids: Sequence[UUID | str], backends_msg_mapper: dict[Any, dict[str, Any]]) -> None:
    with TaskLog(logger, gettext('Publish the station message')) as log:
        if not backends_msg_mapper:
            log.skip(gettext('No notification channels are configured.'), 0)
        Message.send_msg(receive_user_ids, backends_msg_mapper, task_log=log)
    if log.failures:
        raise RuntimeError('Notification delivery failed on one or more channels')


class CustomMsgTemplateBase:
    _registry = []

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if cls is not CustomMsgTemplateBase and getattr(cls, "template_name", None):
            CustomMsgTemplateBase._registry.append(cls)

    @classmethod
    def as_dict(cls):
        return {
            "template_name": cls.template_name,
            "subject": cls.subject,
            "label": getattr(cls, 'template_label', cls.subject),
            "contexts": cls.contexts,
        }


class Message(CustomMsgTemplateBase, metaclass=MessageType):
    """
    这里封装了什么？
        封装不同消息的模板，提供统一的发送消息的接口
        - publish 该方法的实现与消息订阅的表结构有关
        - send_msg
    """
    message_type_label: StrOrPromise
    category: str
    category_label: StrOrPromise
    text_msg_ignore_links = True

    @classmethod
    def get_message_type(cls):
        return cls.__name__

    def publish_async(self):
        self.publish(is_async=True)

    @classmethod
    def gen_test_msg(cls):
        raise NotImplementedError

    def publish(self, is_async=False):
        raise NotImplementedError

    def get_backend_msg_mapper(self, backends):
        backends = set(backends)
        backends.add(BACKEND.SITE_MSG)  # 站内信必须发
        backends_msg_mapper = {}
        for backend in backends:
            backend = BACKEND(backend)
            if not backend.is_enable:
                continue
            get_msg_method = getattr(self, f'get_{backend}_msg', self.get_common_msg)
            msg = get_msg_method()
            backends_msg_mapper[backend] = msg
        return backends_msg_mapper

    @staticmethod
    def send_msg(
        receive_user_ids: Sequence[UUID | str], backends_msg_mapper: dict[Any, dict[str, Any]],
        task_log: TaskLog | None = None,
    ) -> None:
        for backend, msg in backends_msg_mapper.items():
            if task_log:
                task_log.checked += 1
            try:
                backend = BACKEND(backend)
                users = User.objects.filter(id__in=receive_user_ids).all()
                if task_log:
                    accounts, unbound, __ = backend.client.get_accounts(users)
                    logger.info(gettext(
                        'Channel %(channel)s: matched recipients %(matched)s; '
                        'recipients with a channel account %(bound)s; unbound %(unbound)s.'
                    ), {'channel': backend.label, 'matched': len(users),
                        'bound': len(accounts), 'unbound': len(unbound)})
                    if not accounts:
                        task_log.skip(gettext('No recipients have an account for this notification channel.'))
                        continue
                payload = dict(msg)
                task_id = payload.pop('approval_task_id', None)
                delivered = False
                if task_id:
                    from tickets.chat.channels import fingerprint
                    from tickets.chat.delivery import RetryDelivery, deliver, retry_delivery
                    try:
                        delivered = deliver(task_id, backend.value, list(receive_user_ids))
                    except RetryDelivery:
                        retry_delivery.apply_async(
                            args=(task_id, backend.value, receive_user_ids, fingerprint(backend.value)), countdown=5,
                        )
                        delivered = True
                    except Exception:
                        logger.warning('Card delivery failed for %s', backend.value)
                        if backend in (BACKEND.FEISHU, BACKEND.LARK, BACKEND.SLACK):
                            continue
                if not delivered:
                    result = backend.client().send_msg(users, **payload)
                    if task_log and isinstance(result, (tuple, list)) and result:
                        task_log.fail(gettext('Some recipients could not be reached.'))
                        logger.warning('Notification delivery incomplete: channel=%s failed=%d', backend, len(result))
                        continue
                if task_log:
                    task_log.processed += 1
                    task_log.metric(gettext('Notification channel calls completed'), 1)
            except NotImplementedError:
                if task_log:
                    task_log.skip(gettext('The notification channel does not support this message.'))
                continue
            except SoftTimeLimitExceeded:
                raise
            except Exception as exc:
                if task_log:
                    task_log.fail(gettext('The notification channel raised an error.'))
                logger.error('Notification delivery failed: channel=%s error=%s', backend, type(exc).__name__)

    @classmethod
    def send_test_msg(cls, ding=True, wecom=False):
        msg = cls.gen_test_msg()
        if not msg:
            return

        from users.models import User
        users = User.objects.filter(username='admin')
        backends = []
        if ding:
            backends.append(BACKEND.DINGTALK)
        if wecom:
            backends.append(BACKEND.WECOM)
        msg.send_msg(users, backends)

    @staticmethod
    def get_common_msg() -> dict:
        return {'subject': '', 'message': ''}

    def get_html_msg(self) -> dict:
        return self.get_common_msg()

    @staticmethod
    def html_to_markdown(html_msg):
        content = html_msg['message']
        html_msg['message'] = convert_html_to_markdown(content)
        return html_msg

    def get_markdown_msg(self) -> dict:
        return self.html_to_markdown(self.get_html_msg())

    def get_text_msg(self) -> dict:
        msg = self.get_html_msg()
        content = msg['message']
        msg['message'] = convert_html_to_text(content)
        return msg

    @lazyproperty
    def common_msg(self) -> dict:
        return self.get_common_msg()

    @lazyproperty
    def text_msg(self) -> dict:
        msg = self.get_text_msg()
        return msg

    @lazyproperty
    def markdown_msg(self):
        return self.get_markdown_msg()

    @lazyproperty
    def html_msg(self) -> dict:
        msg = self.get_html_msg()
        return msg

    @lazyproperty
    def html_msg_with_sign(self):
        msg = self.get_html_msg()
        msg['message'] = textwrap.dedent("""
        {}
        <small>
        <br />
        —
        <br />
        {}
        </small>
        """).format(msg['message'], self.signature)
        return msg

    @lazyproperty
    def text_msg_with_sign(self):
        msg = self.get_text_msg()
        msg['message'] = textwrap.dedent("""
        {}
        —
        {}
        """).format(msg['message'], self.signature)
        return msg

    @lazyproperty
    def signature(self):
        return get_login_title()

    # --------------------------------------------------------------
    # 支持不同发送消息的方式定义自己的消息内容，比如有些支持 html 标签
    def get_dingtalk_msg(self) -> dict:
        from .rendering import format_server_time

        # 钉钉相同的消息一天只能发一次，所以给所有消息添加基于时间的序号，使他们不相同
        message = self.markdown_msg['message']
        time = format_server_time(utc_now())
        suffix = '\n{}: {}'.format(_('Time'), time)

        return {
            'subject': self.markdown_msg['subject'],
            'message': message + suffix
        }

    def get_wecom_msg(self) -> dict:
        return self.markdown_msg

    def get_feishu_msg(self) -> dict:
        return self.markdown_msg

    def get_lark_msg(self) -> dict:
        return self.markdown_msg

    def get_email_msg(self) -> dict:
        return self.html_msg_with_sign

    def get_site_msg_msg(self) -> dict:
        return self.html_msg

    def get_slack_msg(self) -> dict:
        return self.markdown_msg

    def get_sms_msg(self) -> dict:
        return self.text_msg_with_sign

    @classmethod
    def get_all_sub_messages(cls):
        def get_subclasses(cls):
            """returns all subclasses of argument, cls"""
            if issubclass(cls, type):
                subclasses = cls.__subclasses__(cls)
            else:
                subclasses = cls.__subclasses__()
            for subclass in subclasses:
                subclasses.extend(get_subclasses(subclass))
            return subclasses

        messages_cls = get_subclasses(cls)
        return messages_cls

    @classmethod
    def test_all_messages(cls, ding=True, wecom=False):
        messages_cls = cls.get_all_sub_messages()

        for _cls in messages_cls:
            try:
                _cls.send_test_msg(ding=ding, wecom=wecom)
            except NotImplementedError:
                continue


class SystemMessage(Message):
    def publish(self, is_async=False):
        subscription = SystemMsgSubscription.objects.get(
            message_type=self.get_message_type()
        )

        # 只发送当前有效后端
        receive_backends = subscription.receive_backends
        receive_backends = BACKEND.filter_enable_backends(receive_backends)

        users = [
            *subscription.users.all(),
            *chain(*[g.users.all() for g in subscription.groups.all()])
        ]
        for user in users:
            with activate_user_language(user):
                backends_msg_mapper = self.get_backend_msg_mapper(receive_backends)
                if is_async:
                    publish_task.delay([user.id], backends_msg_mapper)
                else:
                    self.send_msg([user.id], backends_msg_mapper)

    @classmethod
    def post_insert_to_db(cls, subscription: SystemMsgSubscription):
        pass

    @classmethod
    def gen_test_msg(cls):
        raise NotImplementedError


class UserMessage(Message):
    user: User

    def __init__(self, user):
        self.user = user

    def publish(self, is_async=False):
        """
        发送消息到每个用户配置的接收方式上
        """
        sub = UserMsgSubscription.objects.get(user=self.user)
        with activate_user_language(self.user):
            backends_msg_mapper = self.get_backend_msg_mapper(sub.receive_backends)
            receive_user_ids = [self.user.id]
            if is_async:
                publish_task.delay(receive_user_ids, backends_msg_mapper)
            else:
                self.send_msg(receive_user_ids, backends_msg_mapper)

    @classmethod
    def get_test_user(cls):
        from users.models import User
        return User.objects.all().first()

    @classmethod
    def gen_test_msg(cls):
        raise NotImplementedError


class WebhookDisabledMessage(SystemMessage):
    category = 'Webhook'
    category_label = _('Webhook')
    message_type_label = _('Webhook disabled')

    def __init__(self, webhook: 'Webhook') -> None:
        self.webhook = webhook

    def get_html_msg(self) -> dict:
        from django.utils.html import format_html

        webhook = self.webhook
        subject = gettext('Webhook disabled: %(name)s') % {'name': webhook.name}
        message = format_html(
            '<p>{}</p><p>{}: {}<br/>{}: {}</p><p>{}</p>',
            gettext('A webhook was disabled because its deliveries kept failing.'),
            gettext('Name'), webhook.name,
            gettext('Reason'), webhook.disabled_reason,
            gettext('Check the address and the receiver, then enable the webhook again.'),
        )
        return {'subject': subject, 'message': message}

    @classmethod
    def post_insert_to_db(cls, subscription: SystemMsgSubscription) -> None:
        from rbac.models import Role, RoleBinding

        admin_role = Role.BuiltinRole.system_admin.get_role()
        admin_ids = RoleBinding.objects.filter(role=admin_role).values_list('user_id', flat=True)
        subscription.users.add(*User.objects.filter(id__in=admin_ids))
        subscription.receive_backends = [BACKEND.EMAIL]
        subscription.save()

    @classmethod
    def gen_test_msg(cls) -> 'WebhookDisabledMessage':
        from .models import Webhook

        webhook = Webhook(
            name='Security operations',
            disabled_reason='Disabled after 10 consecutive failed deliveries.',
        )
        return cls(webhook)
