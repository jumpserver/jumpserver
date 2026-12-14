import uuid

from celery import Task, current_task
from django.db import models
from django.utils.module_loading import import_string
from django.utils.translation import gettext_lazy as _

from accounts.const import AutomationTypes as AccountAutomationTypes
from assets.const import AutomationTypes
from assets.models.asset import Asset
from assets.models.node import Node
from common.const.choices import Trigger, Status
from common.db.fields import EncryptJsonDictTextField
from ops.mixin import PeriodTaskModelMixin
from orgs.mixins.models import OrgModelMixin, JMSOrgBaseModel, OrgManager
from users.models import User


REPORT_RECIPIENT_TYPES = {
    AutomationTypes.ping,
    AccountAutomationTypes.verify_account,
    AccountAutomationTypes.change_secret,
    AccountAutomationTypes.check_account,
    AccountAutomationTypes.gather_accounts,
}


class BaseAutomationManager(OrgManager):
    pass


class BaseAutomation(PeriodTaskModelMixin, JMSOrgBaseModel):
    report_recipients = models.ManyToManyField("users.User", verbose_name=_("Recipient"), blank=True)
    accounts = models.JSONField(default=list, verbose_name=_("Accounts"))
    nodes = models.ManyToManyField("assets.Node", blank=True, verbose_name=_("Node"))
    assets = models.ManyToManyField(
        "assets.Asset", blank=True, verbose_name=_("Assets")
    )
    type = models.CharField(max_length=16, verbose_name=_("Type"))
    is_active = models.BooleanField(default=True, verbose_name=_("Is active"))
    params = models.JSONField(default=dict, verbose_name=_("Parameters"))
    last_execution_date = models.DateTimeField(
        null=True, blank=True, verbose_name=_('Last execution date')
    )

    objects = BaseAutomationManager.from_queryset(models.QuerySet)()

    def get_report_template(self):
        raise NotImplementedError

    def __str__(self):
        return self.name + "@" + str(self.created_by)

    class Meta:
        unique_together = [("org_id", "name", "type")]
        verbose_name = _("Automation task")

    @classmethod
    def generate_unique_name(cls, name):
        while True:
            name = name + str(uuid.uuid4())[:8]
            try:
                cls.objects.get(name=name)
            except cls.DoesNotExist:
                return name

    def get_all_assets(self):
        nodes = self.nodes.only("id", "key")
        node_asset_ids = Node.get_nodes_all_assets(*nodes).values_list("id", flat=True)
        direct_asset_ids = self.assets.all().values_list("id", flat=True)
        asset_ids = set(list(direct_asset_ids) + list(node_asset_ids))
        return Asset.objects.filter(id__in=asset_ids)

    def all_assets_group_by_platform(self):
        assets = self.get_all_assets().prefetch_related("platform")
        return assets.group_by_platform()

    # Resolve the task only after model registration to avoid importing task packages here.
    execute_task_path = 'assets.tasks.execute_asset_automation_task'

    @property
    def execute_task(self) -> Task:
        return import_string(self.execute_task_path)

    def get_register_task(self):
        name = f"automation_{self.type}_strategy_period_{str(self.id)[:8]}"
        task = self.execute_task.name
        args = (str(self.id), Trigger.timing, self.type)
        kwargs = {}
        return name, task, args, kwargs

    def get_many_to_many_ids(self, field: str):
        return [str(i) for i in getattr(self, field).all().values_list("id", flat=True)]

    def to_attr_json(self) -> dict[str, object]:
        snapshot: dict[str, object] = {
            "name": self.name,
            "type": self.type,
            "comment": self.comment,
            "accounts": self.accounts,
            "params": self.params,
            "org_id": str(self.org_id),
            "nodes": self.get_many_to_many_ids("nodes"),
            "assets": self.get_many_to_many_ids("assets"),
        }
        if self.type in REPORT_RECIPIENT_TYPES:
            snapshot["recipients"] = self.get_many_to_many_ids("report_recipients")
        return snapshot

    @property
    def execution_model(self):
        return AutomationExecution

    @property
    def executed_amount(self):
        return self.executions.count()

    @property
    def latest_execution(self):
        return self.executions.first()

    def execute(self, trigger=Trigger.manual):
        try:
            request = current_task.request
            eid = request.id
            worker_hostname = request.hostname
        except AttributeError:
            eid = None
            worker_hostname = None
        eid = str(eid or uuid.uuid4())

        task_context = {'celery_task_id': eid}
        if worker_hostname:
            task_context['celery_worker_hostname'] = worker_hostname
        execution = self.execution_model.objects.create(
            id=eid,
            type=self.type,
            trigger=trigger,
            automation=self,
            snapshot={
                **self.to_attr_json(),
                **task_context,
            },
        )
        return execution.start()


class AssetBaseAutomation(BaseAutomation):
    class Meta:
        proxy = True
        verbose_name = _("Asset automation task")


class AutomationExecution(OrgModelMixin):
    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    automation = models.ForeignKey(
        "BaseAutomation",
        related_name="executions",
        on_delete=models.CASCADE,
        verbose_name=_("Automation task"),
        null=True,
    )
    # pending, running, success, failed, terminated
    status = models.CharField(
        max_length=16, default=Status.pending, choices=Status.choices, verbose_name=_("Status")
    )
    date_created = models.DateTimeField(
        auto_now_add=True, verbose_name=_("Date created")
    )
    date_start = models.DateTimeField(
        null=True, verbose_name=_("Date start"), db_index=True
    )
    date_finished = models.DateTimeField(null=True, verbose_name=_("Date finished"))
    type = models.CharField(default='', max_length=32, verbose_name=_("Type"))
    duration = models.DecimalField(default=0, max_digits=10, decimal_places=2, verbose_name=_("Duration"))
    snapshot = EncryptJsonDictTextField(
        default=dict, blank=True, null=True, verbose_name=_("Automation snapshot")
    )
    trigger = models.CharField(
        max_length=128,
        default=Trigger.manual,
        choices=Trigger.choices,
        verbose_name=_("Trigger mode"),
    )
    summary = models.JSONField(default=dict, verbose_name=_("Summary"))
    result = models.JSONField(default=dict, verbose_name=_("Result"))

    class Meta:
        ordering = (
            "org_id",
            "-date_start",
        )
        indexes = [
            models.Index(
                fields=["status", "type"],
                name="assets_ae_status_type_idx",
            ),
        ]
        verbose_name = _("Automation task execution")

    @property
    def is_finished(self):
        return bool(self.date_finished)

    @property
    def is_success(self):
        return self.status == Status.success

    @property
    def manager_type(self):
        return self.snapshot["type"]

    def get_all_asset_ids(self):
        node_ids = self.snapshot.get("nodes", [])
        asset_ids = self.snapshot.get("assets", [])
        nodes = Node.objects.filter(id__in=node_ids)
        node_asset_ids = Node.get_nodes_all_assets(*nodes).values_list("id", flat=True)
        asset_ids = set(list(asset_ids) + list(node_asset_ids))
        return asset_ids

    def get_all_assets(self):
        asset_ids = self.get_all_asset_ids()
        return Asset.objects.filter(id__in=asset_ids)

    def all_assets_group_by_platform(self):
        assets = self.get_all_assets().prefetch_related("platform")
        return assets.group_by_platform()

    @property
    def recipients(self) -> models.QuerySet[User] | list[User]:
        if self.type not in REPORT_RECIPIENT_TYPES:
            return []
        recipients = self.snapshot.get("recipients")
        if not recipients:
            return []
        users = User.objects.filter(id__in=recipients)
        return users

    @property
    def manager(self):
        from assets.automations.endpoint import ExecutionManager

        return ExecutionManager(execution=self)

    def start(self):
        return self.manager.run()
