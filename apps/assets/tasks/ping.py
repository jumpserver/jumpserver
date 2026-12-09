# ~*~ coding: utf-8 ~*~
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING
from uuid import UUID

from celery import shared_task
from celery.result import AsyncResult
from django.utils.translation import gettext_noop, gettext_lazy as _

from assets.const import AutomationTypes
from common.utils import get_logger
from orgs.utils import tmp_to_org, current_org
from .common import quickstart_automation

if TYPE_CHECKING:
    from assets.models import Asset, Node

logger = get_logger(__file__)

__all__ = [
    'test_assets_connectivity_task',
    'test_assets_connectivity_manual',
    'test_node_assets_connectivity_manual',
]


@shared_task(
    verbose_name=_('Test assets connectivity'),
    queue='ansible',
    activity_callback=lambda self, asset_ids, org_id, *args, **kwargs: (asset_ids, org_id),
    description=_(
        "When clicking 'Test Asset Connectivity' in 'Asset Details - Basic Settings' this task will be executed"
    )
)
def test_assets_connectivity_task(
    asset_ids: Sequence[str | UUID], org_id: str, task_name: str | None = None,
    recipients: list[str] | None = None,
) -> None:
    from assets.models import PingAutomation
    if task_name is None:
        task_name = gettext_noop("Test assets connectivity")

    task_name = PingAutomation.generate_unique_name(task_name)
    task_snapshot = {'assets': asset_ids, 'recipients': recipients or []}
    with tmp_to_org(org_id):
        quickstart_automation(task_name, AutomationTypes.ping, task_snapshot)


def test_assets_connectivity_manual(assets: Iterable["Asset"], recipients: list[str] | None = None) -> AsyncResult:
    task_name = gettext_noop("Test assets connectivity ")
    asset_ids = [str(i.id) for i in assets]
    org_id = str(current_org.id)
    return test_assets_connectivity_task.delay(asset_ids, org_id, task_name, recipients=recipients)


def test_node_assets_connectivity_manual(node: "Node", recipients: list[str] | None = None) -> AsyncResult:
    task_name = gettext_noop("Test if the assets under the node are connectable ")
    asset_ids = node.get_all_asset_ids()
    asset_ids = [str(i) for i in asset_ids]
    org_id = str(current_org.id)
    return test_assets_connectivity_task.delay(asset_ids, org_id, task_name, recipients=recipients)
