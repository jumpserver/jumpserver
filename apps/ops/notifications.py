from time import time

from django.conf import settings
from django.core.cache import cache
from django.template.loader import render_to_string
from django.utils.functional import Promise
from django.utils.translation import gettext
from django.utils.translation import gettext_lazy as _

from notifications.backends import BACKEND
from notifications.models import SystemMsgSubscription
from notifications.notifications import SystemMessage
from terminal.const import TerminalType
from terminal.models import Terminal
from terminal.models.component.status import Status
from users.models import User

__all__ = ('ServerPerformanceMessage', 'ServerPerformanceCheckUtil')


class ServerPerformanceMessage(SystemMessage):
    category = 'Components'
    category_label = _('Component')
    message_type_label = _('Server performance')

    def __init__(self, terms_with_errors):
        self.terms_with_errors = terms_with_errors

    def get_html_msg(self) -> dict:
        terms_with_errors = []
        subject = gettext("Component health check warning")
        for term, errors in self.terms_with_errors:
            formatted_errors = []
            for error in errors:
                item, kwargs = error
                # format 不能提前，否则会用系统默认语言翻译
                msg = item.format(**kwargs)
                formatted_errors.append(msg)
            terms_with_errors.append((term, formatted_errors))
        context = {
            'terms_with_errors': terms_with_errors
        }
        message = render_to_string('ops/_msg_terminal_performance.html', context)
        return {
            'subject': subject,
            'message': message
        }

    @classmethod
    def post_insert_to_db(cls, subscription: SystemMsgSubscription):
        from rbac.models import Role, RoleBinding
        # Todo: 需要更改这里
        admin_role = Role.BuiltinRole.system_admin.get_role()
        admins_ids = RoleBinding.objects.filter(role=admin_role).values_list('user_id', flat=True)
        admins = User.objects.filter(id__in=admins_ids)
        subscription.users.add(*admins)
        subscription.receive_backends = [BACKEND.EMAIL]
        subscription.save()

    @classmethod
    def gen_test_msg(cls):
        from terminal.models import Terminal
        items_mapper = ServerPerformanceCheckUtil.items_mapper
        terms_with_errors = []
        terms = Terminal.objects.all()[:5]

        for i, term in enumerate(terms, 1):
            errors = []
            for item, data in items_mapper.items():
                msg = data['alarm_msg_format']
                max_threshold = data['max_threshold']
                value = 123 // i + 1
                msg = msg.format(max_threshold=max_threshold, value=value, name=term.name)
                errors.append(msg)
            terms_with_errors.append([term, errors])
        return cls(terms_with_errors)


class ServerPerformanceCheckUtil(object):
    items_mapper = {
        'is_alive': {
            'default': False,
            'max_threshold': False,
            'alarm_msg_format': _('The component is offline: {name}')
        },
        'disk_used': {
            'default': 0,
            'max_threshold': 80,
            'alarm_msg_format': _('Disk used more than {max_threshold}%: => {value}')
        },
        'memory_used': {
            'default': 0,
            'max_threshold': 85,
            'alarm_msg_format': _('Memory used more than {max_threshold}%: => {value}'),
        },
        'cpu_load': {
            'default': 0,
            'max_threshold': 5,
            'alarm_msg_format': _('CPU load more than {max_threshold}: => {value}'),
        },
    }

    def __init__(self) -> None:
        self.terms_with_errors = []
        self._terminals = []
        self._offline_notice_keys: list[str] = []
        self.inactive_count = 0

    def check_and_publish(self):
        self.check()
        self.publish()

    def check(self) -> None:
        self.terms_with_errors = []
        self._offline_notice_keys = []
        self.initial_terminals()

        for term in self._terminals:
            errors = self.check_terminal(term)
            if not errors:
                continue
            self.terms_with_errors.append((term, errors))

    def check_terminal(self, term: Terminal) -> list[tuple[Promise, dict[str, object]]]:
        errors = []
        for item, data in self.items_mapper.items():
            result = self.check_item(term, item, data)
            if not result:
                continue
            if item == 'is_alive' and not self.reserve_offline_notice(term):
                continue
            errors.append(result)
        return errors

    def reserve_offline_notice(self, term: Terminal) -> bool:
        key = term.OFFLINE_NOTICE_KEY.format(term.id)
        lock = f'{key}:lock'
        if not cache.add(lock, True, timeout=30):
            return False
        try:
            # 记录上次提醒时间，持续离线期间修改间隔也能在下次巡检生效。
            now = time()
            last = cache.get(key)
            interval = settings.TERMINAL_OFFLINE_NOTICE_INTERVAL_MINUTES * 60
            if last is not None and now - last < interval:
                return False
            cache.set(key, now, timeout=7 * 24 * 60 * 60)
            self._offline_notice_keys.append(key)
            return True
        finally:
            cache.delete(lock)

    @staticmethod
    def check_item(term, item, data):
        default = data['default']
        max_threshold = data['max_threshold']
        value = getattr(term.stat, item, default)

        if isinstance(value, bool) and value != max_threshold:
            return
        elif isinstance(value, (int, float)) and value < max_threshold:
            return
        msg = data['alarm_msg_format']
        kwargs = {'name': term.name, 'value': value, 'max_threshold': max_threshold}
        return msg, kwargs

    def publish(self) -> None:
        if not self.terms_with_errors:
            return
        try:
            ServerPerformanceMessage(self.terms_with_errors).publish_async()
        except Exception:
            if self._offline_notice_keys:
                cache.delete_many(self._offline_notice_keys)
            raise
        from notifications.webhooks import triggers
        triggers.component_performance_alerts(self.terms_with_errors)

    def initial_terminals(self) -> None:
        terminals = []
        self.inactive_count = 0
        exclude_types = [TerminalType.core, TerminalType.celery, TerminalType.kael]
        if not settings.XPACK_LICENSE_IS_VALID:
            exclude_types.append(TerminalType.magnus)
        candidates = (
            Terminal.objects.filter(is_deleted=False).exclude(type__in=exclude_types)
            .select_related('user').only('id', 'name', 'type', 'user__is_active')
        )
        for terminal in candidates:
            if not terminal.is_active:
                self.inactive_count += 1
                continue
            terminals.append(terminal)

        stats = Status.get_terminal_latest_stats(terminals)
        for terminal in terminals:
            terminal.stat = stats.get(terminal.pk)
        self._terminals = terminals
