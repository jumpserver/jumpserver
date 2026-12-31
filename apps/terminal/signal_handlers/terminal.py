from uuid import UUID

from django.db.models.signals import post_save
from django.dispatch import receiver

from common.decorators import on_transaction_commit
from common.utils import get_logger
from common.utils.connection import RedisPubSub
from ..const import TaskNameType
from ..models import Task, Session

logger = get_logger(__file__)


def terminal_task_channel(terminal_id: UUID) -> RedisPubSub:
    return RedisPubSub(f'fm.terminal_task.{terminal_id}')


@receiver(post_save, sender=Task)
@on_transaction_commit
def on_task_created(sender: type[Task], instance: Task, created: bool, **kwargs: object) -> None:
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
    if instance.terminal_id is not None and not instance.is_finished:
        terminal_task_channel(instance.terminal_id).publish(str(instance.pk))
