from django.db.models.signals import post_save, pre_delete, pre_save
from django.dispatch import receiver
from django.utils.functional import LazyObject

from common.decorators import on_transaction_commit
from common.utils import get_logger
from common.utils.connection import RedisPubSub
from settings.models import Setting
from ..const import TaskNameType
from ..models import Task, Session
from ..utils.replay_pki import PKI_ERRORS, save_retired_key
from ..utils.replay_signature import terminal_public_key

logger = get_logger(__file__)


class ComponentEventChan(LazyObject):
    def _setup(self):
        self._wrapped = RedisPubSub('fm.component_event_chan')


component_event_chan = ComponentEventChan()


@receiver(post_save, sender=Task)
@on_transaction_commit
def on_task_created(sender, instance: Task, created, **kwargs):
    if not created and instance.is_finished:
        # 当组件完成 task 时，修改 session 的 lock 状态
        session_id = instance.args
        name = instance.name
        if name == TaskNameType.lock_session:
            Session.lock_session(session_id)
        elif name == TaskNameType.unlock_session:
            Session.unlock_session(session_id)
        logger.debug(f"signal task post save: {instance.name}, "
                     f"session: {session_id}, "
                     f"is_finished: {instance.is_finished}")
        return
    event = {
        "type": instance.name,
        "payload": {
            "id": str(instance.id),
        },
    }
    component_event_chan.publish(event)


@receiver([pre_save, pre_delete], sender=Setting)
def archive_terminal_public_key(sender: type[Setting], instance: Setting, signal: object, **kwargs: object) -> None:
    if instance.name != 'TERMINAL_HOST_KEY' or instance._state.adding or kwargs.get('raw'):
        return
    previous = sender.objects.filter(pk=instance.pk, name=instance.name).first()
    if previous is None or (signal is pre_save and previous.cleaned_value == instance.cleaned_value):
        return
    # Only the previously configured host key is trusted. Never enroll a key from a replay file.
    spki = terminal_public_key(previous.cleaned_value)
    if spki:
        try:
            save_retired_key(spki)
        except PKI_ERRORS:
            # An unavailable archive must not block a Terminal host key rotation.
            logger.exception('Could not archive the retired Terminal replay verification key')
