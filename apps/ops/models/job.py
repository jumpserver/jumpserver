import json
import logging
import os
import re
import shlex
import shutil
import sys
import time
import traceback
import uuid
from collections import defaultdict
from datetime import timedelta, datetime
from functools import cached_property, partial
from typing import Any, TYPE_CHECKING, cast

from celery import current_task
from django.conf import settings
from django.core.cache import cache
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy as _

__all__ = ["JobTemplate", "JobExecution", "JobExecutionHost", "JMSPermedInventory"]

from simple_history.models import HistoricalRecords

from accounts.models import Account
from acls.models import CommandFilterACL, DataMaskingRule
from ops.acl import match_rejected_login_asset_acl
from assets.const import Protocol
from assets.models import Asset, Protocol as AssetProtocol
from common.db.encoder import ModelJSONFieldEncoder
from common.db.fields import EncryptJsonDictTextField
from ops.ansible import JMSInventory, TaskLogCallback
from ops.ansible.utils import escape_jinja2_syntax, neutralize_jinja2_syntax, quote_ansible_module_arg

"""stop all ssh child processes of the given ansible process pid."""
from ops.ansible.exception import CommandInBlackListException
from ops.ansible.execution import use_ansible_ssh_executor
from ops.job_hooks import JobEvent, dispatch_job_event
from ops.mixin import PeriodTaskModelMixin
from ops.variables import *
from ops.const import (
    RevisionResourceType, Types, RunasPolicies, JobStatus, JobModules, LOGIN_ASSET_ACL_DENIED, JobRunAs, JobTrigger,
    JobHostStatus, JobRetryScope,
)
from ops.database import (
    DATABASE_JOB_MODULES, DATABASE_JOB_PROTOCOLS, NATIVE_DATABASE_JOB_MODULES,
    database_module_matches,
)
from ops.ansible.host_events import PlayStages, build_host_results, inventory_host_map
from ops.run_options import apply_inventory_limit, clean_run_options, merge_run_options, runner_kwargs
from ops.playbook_entry import PlaybookEntryError
from ops.parameters import SECRET_MASK, SecretMasker, masking_output, prefixed, render_arg_value
from ops.utils import merge_nodes_and_assets
from orgs.mixins.models import JMSOrgBaseModel
from perms.models import AssetPermission
from perms.const import ActionChoices
from perms.utils.asset_perm import PermAssetDetailUtil
from perms.utils import UserPermAssetUtil
from terminal.notifications import CommandExecutionAlert
from terminal.notifications import CommandWarningMessage
from terminal.const import RiskLevelChoices
from workspaces.const import WorkspaceAssetAction
from .revision import WorkspaceResource

if TYPE_CHECKING:
    from simple_history.manager import HistoryManager
    from workspaces.models import Workspace
    from ops.workspace_inventory import WorkspaceInventory
    from ops.ansible.callback import DefaultCallback
    from ops.ansible.runner import AdHocRunner, PlaybookRunner, UploadFileRunner
    from ops.credentials import RunBindings
    from ops.targets import TargetPlan
    from ops.models.credential import JobTemplateCredential, JobTemplateVariableSet
    from users.models import User


JOB_EXECUTION_CANCEL_KEY = 'ops:job_execution:cancel:{}'
JOB_EXECUTION_CANCEL_TTL = 24 * 3600


def check_upload_permission(host, *, user, asset, account, **kwargs):
    if host.get('error'):
        return host

    protocols_required = {Protocol.ssh, Protocol.sftp, Protocol.winrm}
    protocols = set(asset.protocols.values_list('name', flat=True))
    if not protocols.intersection(protocols_required):
        host['error'] = _(
            'Asset ({asset}) must have at least one of the following protocols added: SSH, SFTP, or WinRM'
        ).format(asset=asset.name)
        return host

    util = PermAssetDetailUtil(user, asset)
    if not util.check_perm_protocols(protocols_required):
        host['error'] = _(
            'Asset ({asset}) authorization is missing SSH, SFTP, or WinRM protocol'
        ).format(asset=asset.name)
    elif not util.check_perm_actions(account.username, [ActionChoices.upload.value]):
        host['error'] = _(
            'Asset ({asset}) authorization lacks upload permissions'
        ).format(asset=asset.name)
    return host


def get_parent_keys(key, include_self=True):
    keys = []
    split_keys = key.split(':')
    for i in range(len(split_keys)):
        keys.append(':'.join(split_keys[:i + 1]))
    if not include_self:
        keys.pop()
    return keys


def sanitize_job_extra_vars(extra_vars):
    """Drop Ansible connection overrides from job extra vars.

    Extra vars outrank inventory, so ansible_* keys would redirect
    execution or managed credentials. Job user params are namespaced
    as jms_*; this is a fail-closed filter at the runner boundary.
    """
    if not extra_vars or not isinstance(extra_vars, dict):
        return extra_vars or {}
    return {
        key: value
        for key, value in extra_vars.items()
        if not str(key).lower().startswith('ansible_')
    }


class JMSPermedInventory(JMSInventory):
    # The evaluated targets of a job (see JobTemplate.inventory_builder).
    target_plan: 'TargetPlan | None' = None

    def __init__(self,
                 assets,
                 nodes,
                 account_policy='privileged_first',
                 account_prefer='root,Administrator',
                 module=None,
                 host_callback=None,
                 user=None):
        assets = merge_nodes_and_assets(list(nodes), list(assets), user)
        super().__init__(assets, account_policy, account_prefer, host_callback, exclude_localhost=True)
        self.user = user
        self.module = module
        self.assets_accounts_mapper = self.get_assets_accounts_mapper()

    def make_account_vars(self, host, asset, account, automation, protocol, platform, gateway, path_dir,
                          ansible_config):
        if not account:
            host['error'] = _("No account available")
            return host

        protocol_supported_modules_mapping = {
            'mysql': ['mysql'],
            'mariadb': ['mysql'],
            'postgresql': ['postgresql'],
            'sqlserver': ['sqlserver'],
            'ssh': ['playbook', 'shell', 'python', 'win_shell', 'raw', 'huawei'],
            'winrm': ['playbook', 'win_shell', 'shell'],
        }

        database_options = host['jms_asset'].get('database_options', {})
        is_database = database_module_matches(self.module, asset.type, protocol.name, database_options)
        if not is_database and self.module not in protocol_supported_modules_mapping.get(protocol.name, []):
            host['error'] = _("Module {} is not suitable for this asset").format(self.module)
            return host

        if asset.type == 'oceanbase' and database_options.get('tenant_mode') == 'oracle' and self.module != 'oceanbase':
            host['error'] = _("Oracle-mode OceanBase assets require the OceanBase module")
            return host

        if is_database:
            host['ansible_connection'] = 'local'
            host['login_host'] = escape_jinja2_syntax(asset.address)
            host['login_port'] = protocol.port
            host['login_user'] = escape_jinja2_syntax(account.username)
            host['login_password'] = escape_jinja2_syntax(account.secret)
            host['login_db'] = escape_jinja2_syntax(asset.spec_info.get('db_name', ''))
            # Job parameters are jms_* namespaced. Keep trusted TLS/tenant
            # options outside that namespace, like the existing login_* vars.
            host['login_options'] = database_options
            host['ansible_python_interpreter'] = '{{ local_python_interpreter }}'
            if gateway:
                host['jms_gateway'] = {
                    'address': gateway.address, 'port': gateway.port,
                    'username': gateway.username, 'secret': gateway.password,
                    'private_key_path': gateway.get_private_key_path(path_dir)
                }
                host['jms_asset']['port'] = protocol.port
            return host
        return super().make_account_vars(host, asset, account, automation, protocol, platform, gateway, path_dir,
                                         ansible_config)

    def bind_target_plan(self, plan: 'TargetPlan') -> None:
        # Resolve before ACL checks and host classification, including quick runs and previews.
        if plan.default_accounts:
            priority = {name: index for index, name in enumerate(plan.default_accounts)}
            for pk in plan.asset_ids:
                if str(pk) in plan.accounts:
                    continue
                candidates = (a.username for a in self.assets_accounts_mapper.get(pk, ()) if a.username in priority)
                plan.accounts[str(pk)] = min(candidates, key=priority.__getitem__, default='')
        self.target_plan = plan

    def select_account(self, asset: Asset) -> Account | None:
        # A range names exactly one granted username. Never substitute another account.
        username = self.target_plan.accounts.get(str(asset.id)) if self.target_plan else None
        if username is not None:
            if not username:
                return None
            return next((a for a in self.get_asset_sorted_accounts(asset) if a.username == username), None)
        return super().select_account(asset)

    def get_asset_sorted_accounts(self, asset):
        accounts = self.assets_accounts_mapper.get(asset.id, [])
        accounts_sorted = self.sorted_accounts(accounts)
        return list(accounts_sorted)

    def get_assets_accounts_mapper(self) -> dict:
        mapper = defaultdict(set)
        asset_ids = self.assets.values_list('id', flat=True)
        asset_node_keys = Asset.nodes.through.objects \
            .filter(asset_id__in=asset_ids) \
            .values_list('asset_id', 'node__key')

        node_asset_map = defaultdict(set)
        for asset_id, node_key in asset_node_keys:
            all_keys = get_parent_keys(node_key)
            for key in all_keys:
                node_asset_map[key].add(asset_id)

        groups = self.user.groups.all()
        now = timezone.now()
        perms = AssetPermission.objects.filter(is_active=True, date_start__lt=now, date_expired__gt=now) \
            .filter(Q(users=self.user) | Q(user_groups__in=groups)) \
            .filter(Q(assets__in=asset_ids) | Q(nodes__key__in=node_asset_map.keys())) \
            .values_list('assets', 'nodes__key', 'accounts')

        asset_permed_accounts_mapper = defaultdict(set)
        for asset_id, node_key, accounts in perms:
            if asset_id in asset_ids:
                asset_permed_accounts_mapper[asset_id].update(accounts)
            for my_asset in node_asset_map[node_key]:
                asset_permed_accounts_mapper[my_asset].update(accounts)

        accounts = Account.objects.filter(asset__in=asset_ids, is_active=True)
        for account in accounts:
            if account.asset_id not in asset_permed_accounts_mapper:
                continue
            permed_usernames = asset_permed_accounts_mapper[account.asset_id]
            if "@ALL" in permed_usernames or account.username in permed_usernames:
                mapper[account.asset_id].add(account)
        return mapper


class JobTemplateHistoricalRecords(HistoricalRecords):
    def create_history_model(self, model, inherited):
        history_model = super().create_history_model(model, inherited)
        history_model.__module__ = model.__module__
        return history_model


class JobTemplate(WorkspaceResource, JMSOrgBaseModel, PeriodTaskModelMixin):
    if TYPE_CHECKING:
        executions: models.Manager['JobExecution']
        script_id: uuid.UUID | None
        project_id: uuid.UUID | None
        inventory_id: uuid.UUID | None

    revision_type = RevisionResourceType.job_template
    favorited_by = models.ManyToManyField('users.User', related_name='+', editable=False, blank=True)

    name = models.CharField(max_length=128, null=True, verbose_name=_('Name'))
    instant = models.BooleanField(default=False)
    args = models.TextField(max_length=65536, default='', verbose_name=_('Args'), null=True, blank=True)
    module = models.CharField(max_length=128, choices=JobModules.choices, default=JobModules.shell,
                              verbose_name=_('Module'), null=True)
    chdir = models.CharField(default="", max_length=1024, verbose_name=_('Run dir'), null=True, blank=True)
    timeout = models.IntegerField(default=-1, verbose_name=_('Timeout (Seconds)'))
    project = models.ForeignKey('ops.Project', verbose_name=_("Playbook project"), null=True, on_delete=models.SET_NULL)
    # Published revision of the project to run; empty runs its latest published revision.
    project_revision = models.PositiveIntegerField(null=True, blank=True, verbose_name=_('Project revision'))
    # A command job may run a script instead of its own module and args.
    script = models.ForeignKey(
        'ops.Script', null=True, blank=True, on_delete=models.SET_NULL, related_name='job_templates',
        verbose_name=_('Script'),
    )
    # Published revision of the script to run; empty runs its latest published revision.
    script_revision = models.PositiveIntegerField(null=True, blank=True, verbose_name=_('Script revision'))
    type = models.CharField(max_length=128, choices=Types.choices, default=Types.adhoc, verbose_name=_("Type"))
    creator = models.ForeignKey('users.User', verbose_name=_("Creator"), on_delete=models.SET_NULL, null=True)
    assets = models.ManyToManyField('assets.Asset', blank=True, verbose_name=_("Assets"))
    nodes = models.ManyToManyField('assets.Node', blank=True, verbose_name=_("Node"))
    periodic_variable = models.JSONField(default=dict, verbose_name=_('Periodic variable'))
    runas = models.CharField(max_length=128, default='root', verbose_name=_('Run as'))
    runas_policy = models.CharField(max_length=128, choices=RunasPolicies.choices, default=RunasPolicies.skip,
                                    verbose_name=_('Run as policy'))
    comment = models.CharField(max_length=1024, default='', verbose_name=_('Comment'), null=True, blank=True)
    workspace = models.ForeignKey(
        'workspaces.Workspace', null=True, blank=True, on_delete=models.CASCADE, related_name='job_templates',
        verbose_name=_('Workspace'),
    )
    run_as = models.CharField(
        max_length=16, choices=JobRunAs.choices, default=JobRunAs.owner, verbose_name=_('Scheduled run as'),
    )
    owner = models.ForeignKey(
        'users.User', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        verbose_name=_('Owner'), help_text=_('Scheduled runs use this identity when they run as the owner'),
    )
    schedule_paused_reason = models.CharField(
        max_length=512, default='', blank=True, verbose_name=_('Schedule paused reason'),
    )
    schedule_timezone = models.CharField(max_length=64, null=True, editable=False)
    # Retain pending plans from earlier builds until the user saves the schedule.
    draft_schedule = models.JSONField(null=True, editable=False)
    # Default Ansible run options (see ops.run_options); runs may override them.
    run_options = models.JSONField(default=dict, blank=True, verbose_name=_('Run options'))
    # Project entry override. Empty follows the project's versioned default.
    playbook_entry = models.CharField(max_length=128, default='', blank=True, verbose_name=_('Entry file'))
    variable_sets = models.ManyToManyField(
        'ops.VariableSet', through='ops.JobTemplateVariableSet', blank=True, related_name='job_templates',
        verbose_name=_('Variable sets'),
    )
    credentials = models.ManyToManyField(
        'ops.Credential', through='ops.JobTemplateCredential', blank=True, related_name='job_templates',
        verbose_name=_('Credentials'),
    )
    # Targets: an inventory of the workspace, or inline targets: the assets and nodes
    # above (ungrouped hosts) plus groups and vars (see ops.targets).
    inventory = models.ForeignKey(
        'ops.Inventory', null=True, blank=True, on_delete=models.RESTRICT, related_name='job_templates',
        verbose_name=_('Inventory'),
    )
    # Published revision of the inventory to run; empty runs its latest published revision.
    inventory_revision = models.PositiveIntegerField(null=True, blank=True, verbose_name=_('Inventory revision'))
    hooks = models.JSONField(default=list, blank=True, verbose_name=_('Job hooks'))
    # Only these explicitly selected credentials may be injected from the resolved inventory.
    input_bindings = models.JSONField(default=dict, blank=True, verbose_name=_('Parameter sources'))
    inventory_credentials = models.JSONField(default=list, blank=True, verbose_name=_('Inventory credentials'))
    target_ranges = models.JSONField(default=list, blank=True, verbose_name=_('Targets'))
    account_mode = models.CharField(max_length=16, default='inherit', verbose_name=_('Run as policy'))
    account_overrides = models.JSONField(default=list, blank=True, verbose_name=_('Accounts'))
    target_groups = models.JSONField(default=list, blank=True, verbose_name=_('Target groups'))
    target_vars = models.JSONField(default=dict, blank=True, verbose_name=_('Target vars'))
    # Ad hoc commands: run on the hosts of this target group only; empty runs on all.
    target_group = models.CharField(max_length=64, blank=True, default='', verbose_name=_('Target group'))
    version = models.IntegerField(default=0)
    if TYPE_CHECKING:
        history: HistoryManager
    else:
        history = JobTemplateHistoricalRecords(excluded_fields=['latest_revision'])

    workspace_id: 'uuid.UUID | None'
    owner_id: 'uuid.UUID | None'
    variable_set_links: 'models.Manager[JobTemplateVariableSet]'
    credential_links: 'models.Manager[JobTemplateCredential]'

    def __str__(self):
        return self.name

    def save(self, *args: Any, **kwargs: Any) -> None:
        if getattr(self, '_revision_view', False):
            raise RuntimeError('A job template built from a revision cannot be saved')
        fields = kwargs.get('update_fields')
        if fields is None or 'crontab' in fields:
            # A Cron plan keeps its creation timezone until it is removed or replaced by an interval.
            if not self.crontab:
                self.schedule_timezone = None
            elif not self.schedule_timezone:
                self.schedule_timezone = timezone.get_current_timezone_name()
            if fields is not None:
                kwargs['update_fields'] = [*fields, 'schedule_timezone']
        # Only schedule changes should move the Beat cursor.
        kwargs['sync_schedule'] = not self.is_revisioned or 'is_periodic' in (fields or ())
        super().save(*args, **kwargs)

    def set_period_schedule(self) -> None:
        with timezone.override(self.schedule_timezone or timezone.get_current_timezone()):
            super().set_period_schedule()

    @property
    def published_schedule(self) -> dict:
        # Pausing is an operational state, not a change to the published version.
        enabled = self.is_periodic or bool(self.schedule_paused_reason)
        cron = self.crontab if enabled else ''
        schedule = {
            'is_periodic': enabled, 'crontab': cron,
            'interval': self.interval if enabled and not cron else None,
        }
        if enabled and self.team_workspace:
            owner_id = self.owner_id or self.creator_id
            schedule.update(run_as=self.run_as, owner=str(owner_id) if owner_id else None)
        return schedule

    @property
    def is_quick_command(self) -> bool:
        return self.instant and self.type == Types.adhoc

    @property
    def is_revisioned(self) -> bool:
        """Whether runs of this template use published revisions; quick commands and
        file transfers run what they were created with."""
        return not self.instant and self.type != Types.upload_file

    def get_targets(self) -> tuple[models.QuerySet, models.QuerySet]:
        """The assets and nodes to run on: the draft's, or a revision's."""
        from assets.models import Node
        targets = getattr(self, '_revision_targets', None)
        if targets is None:
            return self.assets.all(), self.nodes.all()
        asset_ids, node_ids = targets
        return Asset.objects.filter(id__in=asset_ids), Node.objects.filter(id__in=node_ids)

    def get_history(self, version):
        return self.history.filter(version=version).first()

    @property
    def last_execution(self):
        return self.executions.first()

    @property
    def date_last_run(self) -> datetime:
        return self.last_execution.date_created if self.last_execution else None

    @property
    def summary(self) -> dict:
        summary = {
            "total": self.executions.count(),
            "success": self.executions.filter(status=JobStatus.success).count(),
        }
        return summary

    @property
    def average_time_cost(self) -> int:
        return self.last_execution.time_cost if self.last_execution else 0

    def get_register_task(self):
        from ..tasks import run_ops_job
        name = "run_ops_job_period_{}".format(str(self.id)[:8])
        task = run_ops_job.name
        args = (str(self.id),)
        kwargs = {}
        return name, task, args, kwargs

    @property
    def effective_owner(self) -> 'User | None':
        """The owner of scheduled runs; jobs created before owners existed use their creator."""
        return self.owner if self.owner_id else self.creator

    @property
    def team_workspace(self) -> 'Workspace | None':
        """The team workspace whose asset pool authorizes this job, if any."""
        workspace = self.workspace if self.workspace_id else None
        if not workspace or not workspace.is_team or workspace.org_id != str(self.org_id):
            return None
        return workspace

    def get_target_definition(self) -> dict:
        """Use the run snapshot, the selected inventory revision, or legacy draft/inline targets."""
        from ops.models.inventory import Inventory
        from ops.targets import TargetError
        if self.inventory_id:
            definition = getattr(self, '_inventory_definition', None)
            if definition is not None:
                return definition
            inventory = Inventory.objects.filter(pk=self.inventory_id).first()
            if inventory is None:
                raise TargetError({'inventory': gettext('The inventory of the job no longer exists')})
            if self.account_mode == 'inventory':
                from ops.revisions import get_revision, inventory_definition
                revision = get_revision(inventory, self.inventory_revision)
                if revision is None:
                    raise TargetError({'inventory_revision': gettext('This revision does not exist')})
                return inventory_definition(revision.content)
            return inventory.definition or {}
        assets, nodes = self.get_targets()
        extra = getattr(self, '_revision_target_extra', None)
        groups, variables = extra if extra is not None else (self.target_groups, self.target_vars)
        return {
            'assets': [str(pk) for pk in assets.values_list('id', flat=True)],
            'nodes': [str(pk) for pk in nodes.values_list('id', flat=True)],
            'groups': groups or [], 'vars': variables or {},
            **({'ranges': self.target_ranges} if self.target_ranges else {}),
        }

    def run_target_group(self, options: dict, definition: dict | None = None) -> str:
        from rest_framework.exceptions import ValidationError
        from ops.serializers.inventory import check_target_group

        group = options.get('target_group')
        if not group:
            return self.target_group or ''
        if self.target_group or not (self.run_options or {}).get('prompt_target_group'):
            raise ValidationError({'target_group': gettext('Invalid targets')})
        check_target_group(definition if definition is not None else self.get_target_definition(), group)
        return group

    def get_target_plan(self) -> 'TargetPlan':
        plan = self._evaluate_targets()
        if plan.default_accounts:
            # Preflight ACLs need the same resolved username as execution.
            self._build_inventory(plan)
        return plan

    def _evaluate_targets(self) -> 'TargetPlan':
        from ops.targets import evaluate_targets
        return evaluate_targets(
            self.get_target_definition(), workspace=self.team_workspace, user=self.creator,
            account_mode=self.account_mode, account_overrides=self.account_overrides,
            upload=self.type == Types.upload_file,
        )

    @property
    def execution_module(self) -> str:
        return 'playbook' if self.type == Types.playbook else self.module

    @property
    def inventory_builder(self) -> JMSPermedInventory:
        """The JMSInventory that builds the hosts; `target_plan` is the evaluated targets."""
        return self._build_inventory(self._evaluate_targets())

    def _build_inventory(self, plan: 'TargetPlan') -> JMSPermedInventory:
        team_workspace = self.team_workspace
        if team_workspace:
            inventory = self.get_workspace_inventory(team_workspace, plan.assets)
        else:
            host_callback = None
            if self.type == Types.upload_file:
                host_callback = partial(check_upload_permission, user=self.creator)
            inventory = JMSPermedInventory(plan.assets, [],
                                           self.runas_policy, self.runas, host_callback=host_callback,
                                           user=self.creator, module=self.execution_module)
        inventory.bind_target_plan(plan)
        return inventory

    def get_workspace_inventory(self, workspace: 'Workspace', assets: list | None = None) -> 'WorkspaceInventory':
        from ops.workspace_inventory import WorkspaceInventory, check_workspace_upload_protocols

        is_upload = self.type == Types.upload_file
        if assets is None:
            assets = self._evaluate_targets().assets
        return WorkspaceInventory(
            workspace, assets, [], self.runas_policy, self.runas,
            module=self.execution_module,
            host_callback=check_workspace_upload_protocols if is_upload else None,
            action=WorkspaceAssetAction.upload if is_upload else WorkspaceAssetAction.execute,
        )

    @property
    def material(self) -> str:
        if self.type == 'adhoc':
            module, args = self.module, self.args
            if self.project_id and not getattr(self, '_revision_view', False):
                return '{}:{}'.format(self.project.name, self.playbook_entry or self.project.default_entry)
            if self.script_id and not getattr(self, '_revision_view', False):
                # The draft of a template that runs a script shows the script draft.
                script = self.script
                module, args = (script.module, script.args) if script else (module, args)
            return "{}:{}".format(module, args)
        if self.type == 'playbook':
            project, creator = self.project, self.creator
            return "{}:{}:{}".format(
                getattr(self.org, 'name', ''), creator.name if creator else '', project.name if project else '',
            )

    def create_execution(
            self, creator: 'User | None' = None, *, trigger: str = JobTrigger.manual, as_system: bool = False,
            run_options: dict | None = None, revisions: dict | None = None,
            published_id: str | None = None,
    ) -> 'JobExecution':
        """Create an execution; `revisions` comes from ops.revisions.resolve_run_revisions
        and defaults to the latest published revisions."""
        from ops.revisions import resolve_run_revisions, revision_job

        if revisions is None:
            revisions = resolve_run_revisions(self)
        if as_system:
            creator = None
            creator_display = gettext('System (job {name}, last configured by {user})').format(
                name=self.name, user=self.updated_by or self.creator or '-',
            )
        else:
            creator = creator or self.creator
            creator_display = str(creator) if creator else None
        job = revision_job(self, revisions)
        return JobExecution.objects.create(
            id=uuid.UUID(published_id) if published_id else uuid.uuid4(),
            task_id=published_id, job_template=self, job_version=self.version,
            material=job.material, job_type=Types[job.type].value,
            creator=creator, creator_display=creator_display, trigger=trigger,
            run_options=merge_run_options(job.run_options, run_options, job.type),
            **revisions,
        )

    class Meta:
        verbose_name = _("Job")
        unique_together = [('name', 'org_id', 'workspace', 'type')]
        ordering = ['date_created']


zombie_task_exception = Exception(
    'This task has been marked as a zombie task because it has not updated its status for too long')


class JobExecution(JMSOrgBaseModel):
    if TYPE_CHECKING:
        job_template_id: uuid.UUID | None
        template_revision_id: uuid.UUID | None
        script_revision_id: uuid.UUID | None
        project_revision_id: uuid.UUID | None
        inventory_revision_id: uuid.UUID | None

    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    task_id = models.UUIDField(null=True)
    status = models.CharField(max_length=16, verbose_name=_('Status'), default=JobStatus.running)
    job_template = models.ForeignKey(
        JobTemplate, on_delete=models.SET_NULL, related_name='executions', null=True,
        verbose_name=_('Job'),
    )
    # Keep history scoped even when the job or its workspace is removed.
    workspace_id = models.UUIDField(null=True, editable=False, db_index=True)
    job_version = models.IntegerField(default=0)
    # The published revisions this execution ran; empty for draft runs, quick commands,
    # file transfers and executions from before revisions (those use `job_version`).
    template_revision = models.ForeignKey(
        'ops.ResourceRevision', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        verbose_name=_('Template revision'),
    )
    script_revision = models.ForeignKey(
        'ops.ResourceRevision', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        verbose_name=_('Script revision'),
    )
    project_revision = models.ForeignKey(
        'ops.ResourceRevision', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        verbose_name=_('Project revision'),
    )
    inventory_revision = models.ForeignKey(
        'ops.ResourceRevision', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        verbose_name=_('Inventory revision'),
    )
    # A trial run of the unpublished draft.
    is_draft_run = models.BooleanField(default=False, verbose_name=_('Draft run'))
    # Unpublished inputs belong to the execution, never to the public revision history.
    draft_snapshot = models.JSONField(null=True, blank=True, editable=False)
    # None for legacy and unattended runs. Never persist connection secrets here.
    confirmed_targets = models.JSONField(null=True, editable=False)
    # The credentials and variable sets a run used: ids, names and kinds, never values.
    bindings = models.JSONField(default=dict, blank=True, verbose_name=_('Bindings'))
    parameters = models.JSONField(default=dict, verbose_name=_('Parameters'))
    # Values of secret parameters for this run, encrypted; `parameters` holds a mask
    # for them. Cleared when the run finishes.
    secret_parameters = EncryptJsonDictTextField(null=True, blank=True, default=None, verbose_name=_('Secret parameters'))
    # The run options this execution used: the job defaults with run-time overrides.
    run_options = models.JSONField(default=dict, blank=True, verbose_name=_('Run options'))
    # The playbook file this execution ran.
    playbook_entry = models.CharField(max_length=128, default='', blank=True, verbose_name=_('Entry file'))
    result = models.JSONField(encoder=ModelJSONFieldEncoder, blank=True, null=True, verbose_name=_('Result'))
    summary = models.JSONField(encoder=ModelJSONFieldEncoder, default=dict, verbose_name=_('Summary'))
    creator = models.ForeignKey('users.User', verbose_name=_("Creator"), on_delete=models.SET_NULL, null=True)
    creator_display = models.CharField(max_length=258, null=True, editable=False)
    trigger = models.CharField(
        max_length=16, choices=JobTrigger.choices, default=JobTrigger.manual, verbose_name=_('Trigger'),
    )
    # A rerun of an earlier execution: of all its hosts, or only the failed ones.
    retry_of = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True, related_name='retries',
        verbose_name=_('Retry of'),
    )
    retry_scope = models.CharField(
        max_length=16, choices=JobRetryScope.choices, default='', blank=True, verbose_name=_('Retry scope'),
    )

    creator_id: 'uuid.UUID | None'
    date_created = models.DateTimeField(auto_now_add=True, verbose_name=_('Date created'))
    date_start = models.DateTimeField(null=True, verbose_name=_('Date start'), db_index=True)
    date_finished = models.DateTimeField(null=True, verbose_name=_("Date finished"))

    material = models.TextField(default='', verbose_name=_('Material'), null=True, blank=True)
    job_type = models.CharField(max_length=128, choices=Types.choices, default=Types.adhoc,
                                verbose_name=_("Material Type"))

    # Inventory name -> asset id (or null for older host results without an id).
    retry_targets = models.JSONField(null=True, editable=False)

    def save(self, *args: Any, **kwargs: Any) -> None:
        if self._state.adding and self.job_template is not None:
            self.workspace_id = self.job_template.workspace_id
            # The API publishes manual runs with this id, including retries.
            if self.trigger == JobTrigger.manual and not self.task_id:
                self.task_id = self.id
        super().save(*args, **kwargs)

    # clean up zombie execution
    def get_status_display(self):
        return dict(JobStatus.choices).get(self.status, self.status)

    @classmethod
    def clean_unexpected_execution(cls) -> tuple[int, int]:
        now = timezone.now()
        active = cls.objects.filter(status=JobStatus.running, date_finished__isnull=True)
        expired = active.filter(
            Q(date_start__lt=now - timedelta(hours=3)) |
            Q(date_start__isnull=True, date_created__lt=now - timedelta(days=1))
        )
        checked, cleaned = active.count(), 0
        for pk in expired.values_list('pk', flat=True).iterator():
            # Recheck under lock in case a worker just claimed this queued run.
            with transaction.atomic():
                execution = expired.select_for_update().filter(pk=pk).first()
                if execution:
                    execution.set_error(zombie_task_exception if execution.date_start else 'Queue wait exceeded 24 hours')
                    cleaned += 1
        return checked, cleaned

    @property
    def queue_time(self) -> float:
        if self.date_created is None:
            return 0.0
        end = self.date_start or self.date_finished or timezone.now()
        return max(0.0, (end - self.date_created).total_seconds())

    _current_job_cache: Any = None

    @property
    def current_job(self) -> Any:
        """Resolve the published revision or draft snapshot used by this execution."""
        if self._current_job_cache is not None:
            return self._current_job_cache
        from ops.revisions import execution_job
        job = execution_job(self)
        if (self.draft_snapshot or self.template_revision_id or self.script_revision_id or self.project_revision_id
                or self.inventory_revision_id):
            # Revisions never change, so the resolved template can be kept.
            self._current_job_cache = job
        return job

    @property
    def revisions(self) -> dict:
        """The revision fields of this execution, for reruns of the same content."""
        return {
            'template_revision': self.template_revision, 'script_revision': self.script_revision,
            'project_revision': self.project_revision, 'inventory_revision': self.inventory_revision,
            'is_draft_run': self.is_draft_run, 'draft_snapshot': self.draft_snapshot,
        }

    @cached_property
    def inventory(self) -> JMSPermedInventory:
        inventory = self.current_job.inventory_builder
        if self.confirmed_targets is not None and inventory.target_plan is not None:
            # Select the confirmed username from the currently granted accounts, without fallback.
            inventory.target_plan.accounts.update({
                pk: host['account'] for pk, host in self.confirmed_targets.items()
            })
        return inventory

    @property
    def target_plan(self) -> 'TargetPlan':
        plan = self.inventory.target_plan
        if plan is None:
            from ops.targets import TargetPlan
            plan = TargetPlan()
        return plan

    @property
    def target_group(self) -> str:
        """The target group a job is narrowed to; '' runs on every host."""
        job = self.current_job
        if job is None or job.type not in (Types.adhoc, Types.playbook):
            return ''
        return job.run_target_group(self.run_options or {})

    @cached_property
    def inventory_vars(self) -> dict:
        """The `all.vars` of the run's inventory: variable sets, then global target vars."""
        if self.job_type == Types.upload_file:
            return {}
        values = dict(self.run_bindings.variables)
        values.update(self.target_plan.vars)
        return values

    @cached_property
    def inventory_var_names(self) -> set[str]:
        """Names the inventory sets for some host: variable sets and target vars."""
        if self.job_type == Types.upload_file:
            return set()
        return set(self.inventory_vars) | self.target_plan.group_var_names

    @cached_property
    def extra_vars(self):
        if isinstance(self.parameters, str):
            parameters = json.loads(self.parameters)
        else:
            parameters = dict(self.parameters) if self.parameters else {}
        # Secret values replace their masks only for the run itself.
        secrets = self.secret_parameters if isinstance(self.secret_parameters, dict) else {}
        for key, value in secrets.items():
            if parameters.get(key) == SECRET_MASK:
                parameters[key] = value
        parameters = self.run_bindings.merge_extra_vars(parameters, self.inventory_var_names)
        parameters = sanitize_job_extra_vars(parameters)
        parameters.update(self.gather_static_variables())
        return parameters

    @cached_property
    def run_bindings(self) -> 'RunBindings':
        """The credentials and variable sets of this run, with their current values."""
        from ops.credentials import resolve_execution_bindings
        return resolve_execution_bindings(self)

    @property
    def runner_extra_vars(self) -> dict:
        # Values are literal data: Ansible must never render Jinja in them.
        return cast(dict, escape_jinja2_syntax(self.extra_vars))

    @cached_property
    def secret_masker(self) -> SecretMasker:
        secrets = self.secret_parameters if isinstance(self.secret_parameters, dict) else {}
        values = list(secrets.values())
        try:
            values.extend(self.run_bindings.secrets)
        except Exception:  # The run fails on the same error; mask what is known.
            pass
        return SecretMasker(values)

    def uniform_inventory_value(self, name: str) -> Any:
        """The inventory value of `name` on every target host; ValueError when hosts differ
        (ad hoc commands are rendered once for all hosts) or none has it."""
        plan = self.target_plan
        missing = object()
        if name not in plan.group_var_names:
            if name in self.inventory_vars:
                return self.inventory_vars[name]
            raise ValueError(_('Undefined job variable: {name}').format(name=name))
        values = {}
        asset_ids = plan.asset_ids
        if self.target_group:
            asset_ids = [pk for pk in asset_ids if self.target_group in plan.groups_of(pk)]
        for asset_id in asset_ids or [None]:
            value = plan.host_vars(asset_id, self.run_bindings.variables).get(name, missing)
            values[repr(value) if value is not missing else ''] = value
        if len(values) > 1:
            raise ValueError(_(
                'Target groups give {name} different values; an ad hoc command needs one value for every host. '
                'Use a playbook, or a parameter').format(name=name))
        value = next(iter(values.values()))
        if value is missing:
            raise ValueError(_('Undefined job variable: {name}').format(name=name))
        return value

    @cached_property
    def rendered_args(self) -> str:
        def replace_variable(match: re.Match[str]) -> str:
            name = match.group(1)
            key = prefixed(name)
            if key != name:
                # Only declared inputs and bound variables get shorthand. Leave
                # unrelated template syntax, built-ins and arbitrary API keys alone.
                if key in (JMS_USERNAME, JMS_JOB_ID, JMS_JOB_NAME) or not (
                    key in self.run_bindings.parameter_names or key in self.inventory_var_names
                ):
                    return match.group(0)
            if key in self.extra_vars:
                return render_arg_value(self.extra_vars[key])
            return render_arg_value(self.uniform_inventory_value(key))

        # One pass, plain identifiers only. Never evaluate values as expressions.
        return re.sub(r'{{\s*([A-Za-z_]\w*)\s*}}', replace_variable, self.current_job.args or '')

    def compile_shell(self):
        if self.current_job.type != 'adhoc':
            return

        module = self.current_job.module
        args = escape_jinja2_syntax(self.rendered_args)

        if module in NATIVE_DATABASE_JOB_MODULES:
            # SQL remains one literal argument; trusted connection arguments
            # follow it so user SQL cannot override the inventory endpoint.
            shell = 'query="{}" action=query database_type={} '.format(
                quote_ansible_module_arg(args), module,
            )
            shell += ('login_host={{login_host}} login_port={{login_port}} '
                      'login_user={{login_user}} login_password={{login_password}} '
                      'login_database={{login_db}} '
                      'connection_options={{login_options}}')
            return 'database_automation', shell

        db_modules = DATABASE_JOB_MODULES
        db_module_name_map = {
            'mysql': 'community.mysql.mysql_query',
            'mariadb': 'community.mysql.mysql_query',
            'postgresql': 'community.postgresql.postgresql_query',
            'sqlserver': 'mssql_script',
        }
        extra_query_token_map = {
            'sqlserver': 'script'
        }
        extra_login_db_token_map = {
            'sqlserver': 'name'
        }

        if module in db_modules:
            login_db_token = extra_login_db_token_map.get(module, 'login_db')
            query_token = extra_query_token_map.get(module, 'query')
            module = db_module_name_map.get(module, None)
            if not module:
                print('not support db module: {}'.format(module))
                raise Exception('not support db module: {}'.format(module))

            login_args = "login_host={{login_host}} " \
                         "login_user={{login_user}} " \
                         "login_password={{login_password}} " \
                         "login_port={{login_port}} " \
                         "%s={{login_db}} " % login_db_token
            if module == 'mssql_script':
                login_args += "encryption={{jms_asset.encryption | default(None) }} " \
                              "tds_version={{jms_asset.tds_version | default(None) }} "
            # Keep user SQL inside query/script, then set login_* so injected
            # connection keys cannot override inventory.
            shell = '{}="{}" {}'.format(
                query_token, quote_ansible_module_arg(args), login_args
            )
            return module, shell

        if module == 'win_shell':
            module = 'ansible.windows.win_shell'

        if self.current_job.module in ['python']:
            module = "shell"

        shell = args
        if self.current_job.chdir:
            if module == "shell":
                shell += " chdir={}".format(
                    shlex.quote(neutralize_jinja2_syntax(self.current_job.chdir))
                )
        if self.current_job.module in ['python']:
            shell += " executable={}".format(self.current_job.module)

        if module == JobModules.huawei.value:
            module = 'ce_command'
            shell = 'commands="{}" '.format(quote_ansible_module_arg(args))

        return module, shell

    def _save_stages(self, progress: dict) -> None:
        # Stage names are masked on collection. Never overwrite a terminal result.
        try:
            JobExecution.objects.filter(pk=self.pk, date_finished__isnull=True).update(
                summary={**self.summary, **progress},
            )
        except Exception:
            logging.warning('Could not update playbook stages for %s', self.pk)

    def _save_progress(self) -> None:
        # Stop may have finalized the row during inventory preparation.
        JobExecution.objects.filter(pk=self.pk, date_finished__isnull=True).update(
            summary=self.summary, result=self.result,
        )

    def get_runner(self) -> 'AdHocRunner | PlaybookRunner | UploadFileRunner':
        from ops.ansible.runner import AdHocRunner, PlaybookRunner, UploadFileRunner

        inv = self.inventory
        inv.write_to_file(self.inventory_path)
        summary: dict[str, Any] = {"excludes": {}}
        self.summary = self.result = summary
        if self.current_job.type != Types.upload_file:
            # Groups, group vars, variable sets and global target vars (see ops.targets).
            groups = structure_inventory_file(self.inventory_path, self.target_plan, self.run_bindings.variables)
            if groups:
                # Hosts per target group, as built (before the host limit).
                self.summary['groups'] = groups
                self._save_progress()
        if len(inv.exclude_hosts) > 0:
            self.summary.update({"excludes": inv.exclude_hosts})
            self.result.update({"excludes": inv.exclude_hosts})
            self._save_progress()

        # Check the actual generated inventory before any runner can start. Explicit
        # host limits and failed-host retries narrow the run, never expand it.
        if self.target_plan.required_ids:
            available = read_inventory_hosts(self.inventory_path)
            error = self.target_plan.required_error(
                (host['asset_id'] for host in available.values()),
                ({'asset_id': host.get('jms_asset', {}).get('id'), 'name': name, 'error': host['error']}
                 for name, host in inv.exclude_host_details.items()),
            )
            if error:
                shutil.rmtree(os.path.dirname(self.inventory_path), ignore_errors=True)
                raise ValueError(error)

        target_group = self.target_group
        if target_group:
            if not (self.summary.get('groups') or {}).get(target_group):
                raise ValueError(gettext('The target group {name} has no hosts').format(name=target_group))
            skipped = apply_inventory_limit(self.inventory_path, [], target_group=target_group)
            self.summary['target_group'] = target_group
            if skipped:
                print(gettext('Hosts outside the target group {name}: {hosts}').format(
                    name=target_group, hosts=', '.join(skipped)))
                self.summary['target_group_skipped'] = skipped
            self._save_progress()

        run_options = self.effective_run_options
        targets = self.retry_targets
        if targets is None and self.retry_scope == JobRetryScope.failed:
            # Messages queued before retry targets were recorded must still be restricted.
            targets = self.retry_of.failed_targets() if self.retry_of else {}
        if run_options.get('limit') or targets is not None or self.confirmed_targets is not None:
            skipped = apply_inventory_limit(
                self.inventory_path, run_options.get('limit', []), retry_targets=targets,
                confirmed=self.confirmed_targets,
            )
            if skipped:
                print(_('Hosts outside the scope of this run: {hosts}').format(hosts=', '.join(skipped)))
                self.summary['limit_skipped'] = skipped
                self._save_progress()
        # The callback deletes the inventory once Ansible starts; keep what links hosts to assets.
        self.inventory_hosts = read_inventory_hosts(self.inventory_path)
        if self.confirmed_targets is not None:
            actual = {host['asset_id'] for host in self.inventory_hosts.values()}
            for pk, host in self.confirmed_targets.items():
                if pk not in actual:
                    self.summary['excludes'].setdefault(host['name'], gettext('The confirmed target is unavailable'))
        self.summary['target_count'] = len(self.inventory_hosts)
        self._save_progress()
        option_kwargs = runner_kwargs(run_options, self.current_job.type)

        extra_vars = self.runner_extra_vars

        if self.current_job.type == Types.adhoc:
            if self.current_job.project_id and self.playbook_entry != self.current_job.playbook_entry:
                self.playbook_entry = self.current_job.playbook_entry
                self.save(update_fields=['playbook_entry'])
            module, args = self.compile_shell()

            runner = AdHocRunner(
                self.inventory_path,
                self.current_job.module,
                module,
                timeout=self.current_job.timeout,
                module_args=args,
                pattern="all",
                project_dir=self.private_dir,
                extra_vars=extra_vars,
                run_kwargs=option_kwargs,
            )
        elif self.current_job.type == Types.playbook:
            playbook = self.current_job.project
            try:
                entry = playbook.resolve_entry(getattr(self.current_job, 'playbook_entry', ''))
            except PlaybookEntryError as e:
                print('\033[31m{}\033[0m'.format(e))
                raise
            if self.playbook_entry != entry:
                self.playbook_entry = entry
                self.save(update_fields=['playbook_entry'])
            runner = PlaybookRunner(
                self.inventory_path,
                playbook.work_dir,
                self.private_dir,
                entry=entry,
                extra_vars=extra_vars,
                run_kwargs=option_kwargs,
            )
        elif self.current_job.type == Types.upload_file:
            job_id = self.current_job.id
            args = json.loads(self.current_job.args)
            dst_path = args.get('dst_path', '/')
            source = f'{job_id}_{uuid.UUID(args["upload_id"])}' if args.get('upload_id') else str(job_id)
            from ops.upload_audit import record_upload_results
            runner = UploadFileRunner(
                self.inventory_path, self.private_dir, source, dst_path,
                record_results=partial(record_upload_results, self),
            )
        else:
            raise Exception("unsupported job type")
        if not isinstance(runner, UploadFileRunner):
            runner.remote_names = {name for name in self.run_bindings.remote_names
                                   if extra_vars.get('jms_' + name) not in (None, '')}
            if self.run_bindings.env:
                runner.envs.update(self.run_bindings.env)
        return runner

    @property
    def effective_run_options(self) -> dict:
        # Executions are not trusted to hold valid options (old rows, direct writes).
        return clean_run_options(self.run_options, self.current_job.type)

    def gather_static_variables(self):
        default = {
            JMS_JOB_ID: str(self.current_job.id),
            JMS_JOB_NAME: self.current_job.name,
        }
        # System runs have no user; keep the variable defined for scripts that use it.
        default.update({JMS_USERNAME: self.creator.username if self.creator else ''})
        return default

    @property
    def short_id(self):
        return str(self.id).split('-')[-1]

    @property
    def time_cost(self) -> int:
        if not self.date_start:
            return 0
        if self.is_finished:
            return (self.date_finished - self.date_start).total_seconds()
        return (timezone.now() - self.date_start).total_seconds()

    @property
    def timedelta(self) -> timedelta:
        if self.date_start and self.date_finished:
            return self.date_finished - self.date_start
        return None

    @property
    def is_finished(self) -> bool:
        return self.status in [JobStatus.success, JobStatus.failed, JobStatus.timeout]

    @property
    def is_success(self) -> bool:
        return self.status == JobStatus.success

    @property
    def inventory_path(self) -> str:
        return os.path.join(self.private_dir, 'inventory', 'hosts')

    @property
    def private_dir(self) -> str:
        uniq = self.date_created.strftime('%Y%m%d_%H%M%S') + '_' + self.short_id
        job_name = self.current_job.name if self.current_job.name else 'instant'
        return os.path.join(settings.ANSIBLE_DIR, job_name, uniq)

    @transaction.atomic
    def set_error(self, error: object, *, cancelled: bool = False) -> None:
        this = JobExecution.objects.select_for_update().get(pk=self.pk)
        if this.date_finished is not None:
            return
        this.status = JobStatus.failed
        if cancelled:
            this.summary['cancelled'] = True
        this.summary.update({'error': self.secret_masker.text(str(error))})
        this.finish_task(cancelled=cancelled)

    @transaction.atomic
    def set_result(self, cb: 'DefaultCallback') -> None:
        status_mapper = {
            'successful': JobStatus.success,
            # stop() records user cancellation as a terminal failure.
            'canceled': JobStatus.failed,
        }
        this = JobExecution.objects.select_for_update().get(pk=self.pk)
        # A cancellation may already have finalized the run while Ansible was exiting.
        if this.date_finished is not None:
            return
        this.status = status_mapper.get(cb.status, cb.status)
        this.summary.update(cb.summary)
        if this.result:
            this.result.update(cb.result)
        else:
            this.result = cb.result
        this.result = json.loads(json.dumps(this.result).replace('\\u0000', ''))
        # Ansible output may echo the values of secret parameters.
        this.result = self.secret_masker.data(this.result)
        this.summary = self.secret_masker.data(this.summary)
        try:
            with transaction.atomic():
                self.save_host_results(cb)
        except Exception as e:  # The summary and the log still tell the outcome.
            logging.error('Failed to save the host results of execution %s: %s', self.id, e, exc_info=True)
        # Ansible may preserve non-UTF-8 bytes as surrogates, which PostgreSQL JSON rejects.
        for field in ('result', 'summary'):
            value = json.dumps(getattr(this, field), ensure_ascii=False)
            value = value.encode('utf-8', errors='replace').decode('utf-8')
            setattr(this, field, json.loads(value))
        this.finish_task(cancelled=cb.status == 'canceled')

    def save_host_results(self, cb) -> None:
        """Per-host results of the run, from the callback's bounded per-host records."""
        recorder = getattr(cb, 'host_events', None)
        if recorder is None:
            return
        rows = build_host_results(recorder, getattr(cb, 'host_stats', {}) or {},
                                  getattr(self, 'inventory_hosts', {}) or {})
        asset_ids = {str(row['asset_id']) for row in rows if row['asset_id']}
        existing = {str(pk) for pk in Asset.objects.filter(id__in=asset_ids).values_list('id', flat=True)}
        # A runner timeout does not confirm termination on the remote host.
        # Keep completed outcomes and exclude uncertain ones from failed-only retries.
        pending = getattr(cb, 'running_hosts', {}) if getattr(cb, 'status', None) == JobStatus.timeout else {}
        hosts = []
        for row in rows:
            if row['host'] in pending:
                row.update(status=JobHostStatus.timeout, date_finished=None, duration=None)
            asset_id = str(row.pop('asset_id') or '')
            row = self.secret_masker.data(row)
            hosts.append(JobExecutionHost(
                execution=self, asset_id=asset_id if asset_id in existing else None,
                **clean_host_result(row),
            ))
        JobExecutionHost.objects.filter(execution=self).delete()
        JobExecutionHost.objects.bulk_create(hosts, batch_size=500)

    def failed_targets(self) -> dict[str, str | None]:
        """Freeze failed hosts by asset id, with exact names for pre-asset results."""
        hosts = JobExecutionHost.objects.filter(execution=self)
        failed = hosts.filter(status__in=(JobHostStatus.failed, JobHostStatus.unreachable))
        targets = {host: str(pk) if pk else None for host, pk in failed.values_list('host', 'asset_id')}
        if targets or hosts.exists():
            return targets
        summary = self.summary or {}
        names = sorted(set(summary.get('failures') or {}) | set(summary.get('dark') or {}))
        return dict.fromkeys(names)

    def failed_host_names(self) -> list[str]:
        return list(self.failed_targets())

    def finish_task(self, *, cancelled: bool = False) -> None:
        first_finish = self.date_finished is None
        self.date_finished = timezone.now()
        # Secret values are only kept while the run needs them.
        self.secret_parameters = None
        self.save(update_fields=['result', 'status', 'summary', 'date_finished', 'secret_parameters'])
        if not self.date_start and self.task_id:
            # The log page reads Celery state. A revoked delivery can remain in the broker
            # until a worker is free, or never reach a worker at all.
            from .celery import CeleryTaskExecution
            CeleryTaskExecution.objects.filter(
                pk=self.task_id, state__in=('PENDING', 'RECEIVED'), is_finished=False,
            ).update(state='REVOKED' if cancelled else 'FAILURE', is_finished=True, date_finished=self.date_finished)
        if self.status in (JobStatus.failed, JobStatus.timeout):
            from notifications.webhooks import triggers
            triggers.job_execution_failed(self)
        if first_finish:
            dispatch_job_event(self, JobEvent.terminal(self.status, cancelled))

    def set_celery_id(self) -> None:
        if current_task and current_task.request.id:
            self.task_id = current_task.request.id

    def match_command_group(self, acl: CommandFilterACL, asset: Asset) -> bool:
        for cg in acl.command_groups.all():
            matched, __ = cg.match(self.rendered_args)
            if matched:
                if acl.is_action(CommandFilterACL.ActionChoices.accept):
                    return True
                elif acl.is_action(CommandFilterACL.ActionChoices.reject) or acl.is_action(
                        CommandFilterACL.ActionChoices.review):
                    print("\033[31mcommand \'{}\' on asset {}({}) is rejected by acl {}\033[0m"
                          .format(self.secret_masker.text(self.rendered_args), asset.name, asset.address, acl))
                    CommandExecutionAlert({
                        "assets": self.inventory.assets,
                        "input": self.material,
                        "risk_level": RiskLevelChoices.reject,
                        "user": self.creator,
                        "source": _('Quick command') if self.current_job.instant else _('Job'),
                        "reason": _('Matched a command filter policy'),
                        "_cmd_filter_acl": acl,
                    }).publish_async()
                    self.summary.update({
                        'unexecuted': len(self.inventory.assets),
                        'error_code': 'command_acl_rejected',
                    })
                    JobExecution.objects.filter(pk=self.pk, date_finished__isnull=True).update(summary=self.summary)
                    raise Exception("command is rejected by ACL")
                elif acl.is_action(CommandFilterACL.ActionChoices.warning):
                    command = {
                        'input': self.material,
                        'user': self.creator.name,
                        'asset': asset.name,
                        'cmd_filter_acl': str(acl.id),
                        'cmd_group': str(cg.id),
                        'risk_level': RiskLevelChoices.warning,
                        'org_id': self.org_id,
                        '_account': self.acl_account(asset),
                        '_cmd_filter_acl': acl,
                        '_cmd_group': cg,
                        '_org_name': self.org_name,
                    }
                    for reviewer in acl.reviewers.all():
                        CommandWarningMessage(reviewer, command).publish_async()
                    return True
        return False

    def acl_account(self, asset: Asset) -> str:
        return self.target_plan.accounts.get(str(asset.id), self.current_job.runas or '')

    def check_command_acl(self) -> None:
        for asset in self.inventory.assets:
            acls = CommandFilterACL.filter_queryset(
                user=self.creator,
                asset=asset,
                is_active=True,
                account_username=self.acl_account(asset))
            for acl in acls:
                if self.match_command_group(acl, asset):
                    break
        self.check_command_blacklist()

    def check_command_blacklist(self) -> None:
        command = self.rendered_args
        if command and set(command.split()).intersection(set(settings.SECURITY_COMMAND_BLACKLIST)):
            CommandExecutionAlert({
                "assets": self.inventory.assets,
                "input": self.material,
                "risk_level": RiskLevelChoices.reject,
                "user": self.creator or self.creator_display,
                "source": _('Quick command') if self.current_job.instant else _('Job'),
                "reason": _('Matched the job center command blacklist'),
            }).publish_async()
            raise CommandInBlackListException(
                "Command is rejected by black list: {}".format(self.secret_masker.text(command)))

    def check_danger_keywords(self):
        lines = self.current_job.project.check_dangerous_keywords()
        if len(lines) > 0:
            for line in lines:
                print('\033[31mThe {} line of the file \'{}\' contains the '
                      'dangerous keyword \'{}\'\033[0m'.format(line['line'], line['file'], line['keyword']))
            raise Exception("Playbook contains dangerous keywords")

    def check_assets_perms(self):
        assets = self.inventory.assets
        all_permed_assets = UserPermAssetUtil(self.creator).get_all_assets()
        has_permed_assets = set(assets) & set(all_permed_assets)

        error_assets_count = 0
        for asset in assets:
            if asset not in has_permed_assets:
                print("\033[31mAsset {}({}) has no access permission\033[0m".format(asset.name, asset.address))
                error_assets_count += 1

        if error_assets_count > 0:
            raise Exception("You do not have access rights to {} assets".format(error_assets_count))

    def check_data_masking_rules_acls(self) -> None:
        for asset in self.inventory.assets:
            acls = DataMaskingRule.filter_queryset(
                user=self.creator,
                asset=asset,
                is_active=True,
                account_username=self.acl_account(asset)
            )
            if acls and AssetProtocol.objects.filter(asset=asset, name__in=DATABASE_JOB_PROTOCOLS).exists():
                print(
                    "\033[31mcommand \'{}\' on asset {}({}) and account {} is rejected by data masking rules acl {}\033[0m"
                    .format(self.current_job.args, asset.name, asset.address, self.acl_account(asset), list(acls))
                )
                raise Exception("Command is rejected by data masking rules ACL")

    def check_assets_acls(self):
        if self.runs_in_team_workspace:
            # User-matched ACLs do not apply: team workspaces have no user dimension.
            self.check_global_rules()
            return
        self.check_data_masking_rules_acls()
        if self.current_job.type == 'playbook':
            self.check_danger_keywords()
        if self.current_job.type == 'adhoc':
            self.check_command_acl()

    def check_global_rules(self) -> None:
        """Rules that apply to every job, whoever runs it."""
        if self.current_job.type == 'playbook':
            self.check_danger_keywords()
        if self.current_job.type == 'adhoc':
            self.check_command_blacklist()

    @cached_property
    def runs_in_team_workspace(self) -> bool:
        workspace_id = getattr(self.current_job, 'workspace_id', None)
        if not workspace_id:
            return False
        from workspaces.models import Workspace
        job = self.current_job
        return Workspace.objects.team().filter(id=workspace_id, org_id=str(job.org_id)).exists()

    def check_login_asset_acls(self, ip: str | None = None) -> None:
        if self.runs_in_team_workspace:
            return
        plan = getattr(self.inventory, 'target_plan', None)
        asset, _acl = match_rejected_login_asset_acl(
            self.creator, self.inventory.assets, self.current_job.runas, ip, accounts=plan.accounts if plan else None,
        )
        if not asset:
            return
        message = LOGIN_ASSET_ACL_DENIED.format(
            asset=asset.name, address=asset.address
        )
        print(f'\033[31m{message}\033[0m')
        raise Exception(message)

    def is_upload_cancelled(self):
        if self.job_type != Types.upload_file:
            return False
        args = JobTemplate.objects.filter(pk=self.job_template_id).values_list('args', flat=True).first()
        return bool(json.loads(args or '{}').get('upload_cancelled'))

    def record_bindings(self) -> None:
        """Resolve the bound credentials and variable sets, and record which ones the run
        uses (never their values)."""
        from ops.credentials import BindingError
        try:
            bindings = self.run_bindings
        except BindingError as e:
            print('\033[31m{}\033[0m'.format(e))
            raise
        if bindings.snapshot != (self.bindings or {}):
            self.bindings = bindings.snapshot
            self.save(update_fields=['bindings'])

    def before_start(self) -> None:
        if self.is_upload_cancelled():
            raise Exception(_('Task canceled by user'))
        project = (self.draft_snapshot or {}).get('project')
        if project is not None:
            from ops.revisions import project_content, RevisionError
            current = self.current_job.project
            content, _stats = project_content(current, [], current.work_dir)
            if content['files'] != project['files']:
                raise RevisionError({'project': gettext('The project draft has changed. Start a new draft run.')})
        self.record_bindings()
        if not self.runs_in_team_workspace:
            # The asset pool authorizes team workspace jobs; the inventory enforces it.
            self.check_assets_perms()
        self.check_assets_acls()

    def _is_stop_cached(self) -> bool:
        try:
            return bool(cache.get(JOB_EXECUTION_CANCEL_KEY.format(self.id)))
        except Exception as exc:
            # Raising from cancel_callback would abort the runner on a cache outage.
            logging.warning('Failed to check cancellation for job execution %s: %s', self.id, exc)
            return False

    def start(self, **kwargs: Any) -> 'DefaultCallback | None':
        from assets.automations.base.manager import SSHTunnelManager

        self.date_start = timezone.now()
        self.set_celery_id()
        if self._state.adding:
            self.save()
        elif not JobExecution.objects.filter(
            pk=self.pk, status=JobStatus.running, date_start__isnull=True, date_finished__isnull=True,
        ).update(date_start=self.date_start, task_id=self.task_id):
            # Only one delivery can claim the run, even across workers.
            return None
        # Before the inventory and the runner: a new commit changes the project revision.
        from ops.git_sync import sync_before_run
        sync_before_run(self)
        self.before_start()

        try:
            runner = self.get_runner()
        except Exception:
            # Inventory generation may have written keys before the final target checks.
            shutil.rmtree(os.path.dirname(self.inventory_path), ignore_errors=True)
            raise
        runner.cb = TaskLogCallback(self.task_id)
        runner.cb.masker = self.secret_masker
        if self.job_type == Types.playbook:
            runner.cb.host_events.stages = PlayStages(self._save_stages, self.secret_masker.text)
        ssh_tunnel = SSHTunnelManager()
        ssh_tunnel.local_gateway_prepare(runner)
        bindings = self.run_bindings
        # File transfers have no bindings, and their runner manages its directory.
        upload = self.job_type == Types.upload_file
        try:
            if bindings.files:
                bindings.write_files(self.private_dir)
            if not upload:
                # Stop can arrive before the runner has a PID or SSH metadata.
                if self.stop_requested():
                    # The runner normally removes this per-run directory, including
                    # generated keys. It never starts when stopped during preparation.
                    shutil.rmtree(os.path.dirname(self.inventory_path), ignore_errors=True)
                    return None
                # get_ansible_log_verbosity still lets DEBUG_ANSIBLE override it.
                kwargs.setdefault('verbosity', self.effective_run_options.get('verbosity', 0))

            native = not use_ansible_ssh_executor()
            previous_cancel = kwargs.get('cancel_callback')

            def should_cancel() -> bool:
                return (
                    (native and self._is_stop_cached())
                    or (self.is_upload_cancelled() if upload else self.stop_requested())
                    or bool(previous_cancel and previous_cancel())
                )

            kwargs['cancel_callback'] = should_cancel
            dispatch_job_event(self, JobEvent.started)
            with masking_output(self.secret_masker):
                cb = runner.run(**kwargs)
            self.set_result(cb)
            return cb
        except CommandInBlackListException as e:
            print(e)
            self.set_error(e)
        except Exception as e:
            # The traceback may quote secret values.
            logging.error(self.secret_masker.text(traceback.format_exc()))
            self.set_error(e)
        finally:
            close_callback = getattr(runner.cb, 'close', None)
            if close_callback:
                close_callback()
            ssh_tunnel.local_gateway_clean(runner)
            # Also when the private directory is kept (DEBUG_DEV).
            if not upload:
                bindings.remove_files(self.private_dir)

    _next_stop_check = 0.0

    def stop_requested(self) -> bool:
        now = time.monotonic()
        if now < self._next_stop_check:
            return False
        if not JobExecution.objects.filter(pk=self.pk, date_finished__isnull=True).exists():
            return True
        self._next_stop_check = now + 1
        return False

    def stop(self) -> None:
        from ops.signal_handlers import job_execution_stop_pub_sub
        if not self.date_start:
            self.set_error('Job stop by "user cancel"', cancelled=True)
            return

        if not use_ansible_ssh_executor():
            # Notify the worker before accessing the shared workspace.
            try:
                cache.set(JOB_EXECUTION_CANCEL_KEY.format(self.id), 1, JOB_EXECUTION_CANCEL_TTL)
            except Exception as exc:
                logging.warning('Failed to mark job execution %s as canceled: %s', self.id, exc)

        remote_path = os.path.join(self.private_dir, 'remote.json')
        try:
            with open(remote_path) as stream:
                remote = json.load(stream)
        except FileNotFoundError:
            remote = {}
        if remote.get('backend') == 'ssh':
            job_id = str(uuid.UUID(remote['job_id']))
            # Pub/sub listeners may live in Celery's parent process. Persist the
            # request in the shared task directory so prefork workers see it too.
            try:
                cancel_path = os.path.join(self.private_dir, f'cancel-{job_id}')
                fd = os.open(cancel_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
                os.close(fd)
            except FileNotFoundError:
                pass  # The runner has already finished and cleaned its directory.
            job_execution_stop_pub_sub.publish(remote)
            self.set_error('Job stop by "user cancel"', cancelled=True)
            return
        # Keep the PID broadcast for older workers. Cleanup can remove the file at any time.
        try:
            with open(os.path.join(self.private_dir, 'local.pid')) as stream:
                pid = int(stream.read())
            job_execution_stop_pub_sub.publish(pid)
        except FileNotFoundError:
            pass
        except Exception as exc:
            logging.warning('Failed to broadcast the legacy job stop signal: %s', exc)
        self.set_error('Job stop by "user cancel"', cancelled=True)

    class Meta:
        verbose_name = _("Job Execution")
        ordering = ['-date_created']
        indexes = [models.Index(fields=['status', 'workspace_id', 'date_start'], name='ops_execution_queue_idx')]


def structure_inventory_file(path: str, plan: 'TargetPlan', base_vars: dict) -> dict[str, int]:
    """Add groups and variables to the inventory file; returns the hosts per group."""
    from ops.targets import structure_inventory
    with open(path) as stream:
        data = json.load(stream)
    structure_inventory(data, plan, base_vars)
    with open(path, 'w') as stream:
        json.dump(data, stream, indent=4)
    os.chmod(path, 0o600)
    children = (data.get('all') or {}).get('children') or {}
    return {name: len(child.get('hosts') or {}) for name, child in children.items()}


def read_inventory_hosts(path: str) -> dict[str, dict]:
    try:
        with open(path) as stream:
            return inventory_host_map(json.load(stream))
    except (OSError, ValueError):
        return {}


def clean_host_result(row: dict) -> dict:
    """Host result values that PostgreSQL accepts (Ansible may keep NUL or surrogates)."""
    data = json.loads(
        json.dumps(row, default=str, ensure_ascii=False).replace('\\u0000', '')
        .encode('utf-8', errors='replace').decode('utf-8')
    )
    for key in ('date_start', 'date_finished'):
        data[key] = row[key]
    return data


class JobExecutionHost(models.Model):
    """How one host fared in an execution: counts, timing and its task outcomes (bounded;
    the task log keeps the full output)."""
    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    execution = models.ForeignKey(
        JobExecution, on_delete=models.CASCADE, related_name='hosts', verbose_name=_('Execution'),
    )
    asset = models.ForeignKey(
        'assets.Asset', on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False,
        verbose_name=_('Asset'),
    )
    host = models.CharField(max_length=255, verbose_name=_('Host'))
    address = models.CharField(max_length=1024, default='', blank=True, verbose_name=_('Address'))
    status = models.CharField(
        max_length=16, choices=JobHostStatus.choices, default=JobHostStatus.ok, verbose_name=_('Status'),
    )
    ok = models.PositiveIntegerField(default=0, verbose_name=_('OK'))
    changed = models.PositiveIntegerField(default=0, verbose_name=_('Changed'))
    failures = models.PositiveIntegerField(default=0, verbose_name=_('Failed'))
    dark = models.PositiveIntegerField(default=0, verbose_name=_('Unreachable'))
    skipped = models.PositiveIntegerField(default=0, verbose_name=_('Skipped'))
    rescued = models.PositiveIntegerField(default=0, verbose_name=_('Rescued'))
    ignored = models.PositiveIntegerField(default=0, verbose_name=_('Ignored'))
    date_start = models.DateTimeField(null=True, blank=True, verbose_name=_('Date start'))
    date_finished = models.DateTimeField(null=True, blank=True, verbose_name=_('Date finished'))
    duration = models.FloatField(null=True, blank=True, verbose_name=_('Duration'))
    error = models.TextField(default='', blank=True, verbose_name=_('Error'))
    tasks = models.JSONField(default=list, blank=True, verbose_name=_('Tasks'))
    tasks_dropped = models.PositiveIntegerField(default=0, verbose_name=_('Tasks not recorded'))

    class Meta:
        ordering = ('host',)
        verbose_name = _('Job execution host')
        indexes = [models.Index(fields=['execution', 'status'])]

    def __str__(self):
        return f'{self.host}: {self.status}'
