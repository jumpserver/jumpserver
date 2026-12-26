from django.db import transaction
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver
from django.utils.functional import LazyObject

from accounts.models import Account
from common.decorators import on_transaction_commit
from common.signals import django_ready
from common.utils import get_logger
from common.utils.connection import RedisPubSub
from orgs.utils import tmp_to_builtin_org
from users.models import User
from ..models import Applet, AppletHost

logger = get_logger(__file__)


def notify_connect_methods_changed() -> None:
    from terminal.connect_methods import ConnectMethodUtil

    # Clear local cache immediately so same-request and rolled-back TestCase callers see changes.
    ConnectMethodUtil.refresh_methods()
    transaction.on_commit(lambda: applet_host_change_pub_sub.publish(True))


@receiver(post_save, sender=AppletHost)
def on_applet_host_save_notify(sender: object, instance: AppletHost, **kwargs: object) -> None:
    notify_connect_methods_changed()


@receiver(post_save, sender=AppletHost)
@on_transaction_commit
def on_applet_host_create(sender, instance, created=False, **kwargs):
    if not created:
        return
    # 新建时，清除原来的首选，避免一直调度到一个上面
    Applet.clear_host_prefer()
    applets = Applet.objects.exclude(name__in=('chrome', 'dbeaver'), builtin=True)
    instance.applets.set(applets)
    notify_connect_methods_changed()


@receiver(post_delete, sender=User)
def on_user_delete_remove_account(sender, instance, **kwargs):
    account_username = 'js_{}'.format(instance.username)
    with tmp_to_builtin_org(system=1):
        applet_hosts = AppletHost.objects.all().values_list('id', flat=True)
        accounts = Account.objects.filter(asset_id__in=applet_hosts, username=account_username)
        accounts.delete()


@receiver(post_delete, sender=AppletHost)
def on_applet_host_delete(sender: object, instance: AppletHost, **kwargs: object) -> None:
    notify_connect_methods_changed()


@receiver(post_save, sender=Applet)
def on_applet_create(sender: object, instance: Applet, created: bool = False, **kwargs: object) -> None:
    try:
        if not created or (instance.builtin and instance.name in ('chrome', 'dbeaver')):
            return
        hosts = AppletHost.objects.all()
        instance.hosts.set(hosts)
    finally:
        notify_connect_methods_changed()


@receiver(post_delete, sender=Applet)
def on_applet_delete(sender: object, instance: Applet, **kwargs: object) -> None:
    notify_connect_methods_changed()


class AppletHostPubSub(LazyObject):
    def _setup(self):
        self._wrapped = RedisPubSub('fm.applet_host_change')


@receiver(django_ready)
def subscribe_applet_host_change(sender, **kwargs):
    logger.debug("Start subscribe for expire node assets id mapping from memory")

    def on_change(message):
        from terminal.connect_methods import ConnectMethodUtil
        ConnectMethodUtil.refresh_methods()

    applet_host_change_pub_sub.subscribe(on_change)


applet_host_change_pub_sub = AppletHostPubSub()
