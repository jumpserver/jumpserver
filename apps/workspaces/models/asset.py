"""Asset pool of team workspaces.

A grant puts an asset (or every asset under a node) and a set of accounts
into a team workspace. Grants are the workspace's authorization: once
created, executions in the workspace rely on them instead of the asset
permissions of whoever runs the job. Members propose grants through
requests; administrators approve them, or automatic approval rules do.
"""
import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from common.db.fields import JSONManyToManyField
from workspaces.const import (
    WORKSPACE_ALL_ACCOUNTS, WorkspaceAssetAction, WorkspaceAssetApproveType,
    WorkspaceAssetGrantOrigin, WorkspaceAssetRequestStatus,
)
from orgs.mixins.models import JMSOrgBaseModel, OrgManager
from orgs.utils import tmp_to_org

if TYPE_CHECKING:
    from assets.models import Asset
    from workspaces.models import Workspace
    from users.models import User

__all__ = ['WorkspaceAssetGrant', 'WorkspaceAssetRequest', 'WorkspaceAssetAutoApprovalRule']


def accounts_cover(granted: list[str], usernames: list[str] | set[str]) -> bool:
    """Whether the granted account list covers every username."""
    if WORKSPACE_ALL_ACCOUNTS in granted:
        return True
    return set(usernames) <= set(granted)


class WorkspaceOrgModelMixin(models.Model):
    """Save org models in the organization of their workspace."""
    workspace: 'models.ForeignKey[Workspace]'

    class Meta:
        abstract = True

    def save(self, *args: Any, **kwargs: Any) -> None:
        with tmp_to_org(self.workspace.org_id):
            super().save(*args, **kwargs)


def valid_grant_q() -> Q:
    return Q(is_active=True) & (Q(date_expired__isnull=True) | Q(date_expired__gt=timezone.now()))


class WorkspaceAssetGrantManager(OrgManager):
    def valid(self) -> models.QuerySet['WorkspaceAssetGrant']:
        return self.get_queryset().filter(valid_grant_q())


class WorkspaceAssetGrant(WorkspaceOrgModelMixin, JMSOrgBaseModel):
    workspace_id: uuid.UUID
    asset_id: uuid.UUID | None
    node_id: uuid.UUID | None
    workspace = models.ForeignKey(
        'workspaces.Workspace', on_delete=models.CASCADE, related_name='asset_grants', verbose_name=_('Workspace'),
    )
    asset = models.ForeignKey(
        'assets.Asset', null=True, blank=True, on_delete=models.CASCADE,
        related_name='workspace_grants', verbose_name=_('Asset'),
    )
    node = models.ForeignKey(
        'assets.Node', null=True, blank=True, on_delete=models.CASCADE,
        related_name='workspace_grants', verbose_name=_('Node'),
        help_text=_('Includes every asset under the node, including assets added later'),
    )
    accounts = models.JSONField(default=list, verbose_name=_('Accounts'))
    actions = models.IntegerField(default=WorkspaceAssetAction.execute, verbose_name=_('Actions'))
    origin = models.CharField(
        max_length=16, choices=WorkspaceAssetGrantOrigin.choices, default=WorkspaceAssetGrantOrigin.admin,
        verbose_name=_('Origin'),
    )
    approve_type = models.CharField(
        max_length=16, choices=WorkspaceAssetApproveType.choices, default=WorkspaceAssetApproveType.manual,
        verbose_name=_('Approval type'),
    )
    request = models.ForeignKey(
        'workspaces.WorkspaceAssetRequest', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='grants', verbose_name=_('Request'),
    )
    approved_by = models.ForeignKey(
        'users.User', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+', verbose_name=_('Approved by'),
    )
    approved_rule = models.ForeignKey(
        'workspaces.WorkspaceAssetAutoApprovalRule', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='grants', verbose_name=_('Approval rule'),
    )
    date_expired = models.DateTimeField(null=True, blank=True, verbose_name=_('Date expired'))
    is_active = models.BooleanField(default=True, verbose_name=_('Active'))

    objects: ClassVar[WorkspaceAssetGrantManager] = WorkspaceAssetGrantManager()

    class Meta:
        verbose_name = _('Workspace asset grant')
        ordering = ['-date_created']

    def __str__(self) -> str:
        return '{}: {}'.format(self.workspace, self.asset or self.node)

    @property
    def is_effective(self) -> bool:
        if not self.is_active:
            return False
        return self.date_expired is None or self.date_expired > timezone.now()

    def clean(self) -> None:
        if bool(self.asset_id) == bool(self.node_id):
            raise ValidationError(_('Specify either an asset or a node'))
        if not self.accounts:
            raise ValidationError({'accounts': _('Select at least one account')})


class WorkspaceAssetRequest(WorkspaceOrgModelMixin, JMSOrgBaseModel):
    workspace_id: uuid.UUID
    applicant_id: uuid.UUID | None
    workspace = models.ForeignKey(
        'workspaces.Workspace', on_delete=models.CASCADE, related_name='asset_requests', verbose_name=_('Workspace'),
    )
    applicant = models.ForeignKey(
        'users.User', null=True, on_delete=models.SET_NULL, related_name='+', verbose_name=_('Applicant'),
    )
    applicant_display = models.CharField(max_length=256, default='', verbose_name=_('Applicant'))
    assets = models.ManyToManyField('assets.Asset', related_name='+', verbose_name=_('Assets'))
    accounts = models.JSONField(default=list, verbose_name=_('Accounts'))
    actions = models.IntegerField(default=WorkspaceAssetAction.execute, verbose_name=_('Actions'))
    date_expired = models.DateTimeField(null=True, blank=True, verbose_name=_('Date expired'))
    reason = models.CharField(max_length=1024, default='', blank=True, verbose_name=_('Reason'))
    status = models.CharField(
        max_length=16, choices=WorkspaceAssetRequestStatus.choices,
        default=WorkspaceAssetRequestStatus.pending, verbose_name=_('Status'),
    )
    processed_by = models.ForeignKey(
        'users.User', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        verbose_name=_('Processed by'),
    )
    processed_rule = models.ForeignKey(
        'workspaces.WorkspaceAssetAutoApprovalRule', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+', verbose_name=_('Approval rule'),
    )
    process_comment = models.CharField(max_length=1024, default='', blank=True, verbose_name=_('Process comment'))
    date_processed = models.DateTimeField(null=True, blank=True, verbose_name=_('Date processed'))

    class Meta:
        verbose_name = _('Workspace asset request')
        ordering = ['-date_created']
        permissions = [
            ('approve_workspaceassetrequest', _('Can approve workspace asset request')),
        ]

    def __str__(self) -> str:
        return '{}: {}'.format(self.workspace, self.applicant_display)

    @property
    def is_pending(self) -> bool:
        return self.status == WorkspaceAssetRequestStatus.pending


class WorkspaceAssetAutoApprovalRule(JMSOrgBaseModel):
    name = models.CharField(max_length=128, verbose_name=_('Name'))
    priority = models.IntegerField(
        default=50, verbose_name=_('Priority'),
        help_text=_('1-100, the lower the value will be match first'),
        validators=[MinValueValidator(1), MaxValueValidator(100)],
    )
    is_active = models.BooleanField(default=True, verbose_name=_('Active'))
    users = JSONManyToManyField('users.User', default=dict, verbose_name=_('Applicants'))
    workspaces = models.ManyToManyField(
        'workspaces.Workspace', blank=True, related_name='+', verbose_name=_('Workspaces'),
        help_text=_('Leave empty to apply to every team workspace in the organization'),
    )
    assets = JSONManyToManyField('assets.Asset', default=dict, verbose_name=_('Assets'))
    accounts = models.JSONField(
        default=list, verbose_name=_('Accounts'),
        help_text=_('Account usernames that may be approved automatically. Use @ALL for any account.'),
    )
    actions = models.IntegerField(default=WorkspaceAssetAction.execute, verbose_name=_('Actions'))
    max_days = models.IntegerField(
        null=True, blank=True, validators=[MinValueValidator(1)], verbose_name=_('Maximum validity (days)'),
        help_text=_('Grants approved by this rule expire after this many days. Leave empty for no limit.'),
    )

    class Meta:
        verbose_name = _('Workspace asset auto approval rule')
        ordering = ['priority', 'name']
        unique_together = [('org_id', 'name')]

    def __str__(self) -> str:
        return self.name

    def matches(self, request: WorkspaceAssetRequest, user: 'User', assets: list['Asset']) -> bool:
        """Whether this rule approves the whole request on its own."""
        if not self.is_active:
            return False
        workspace_ids = set(self.workspaces.values_list('id', flat=True))
        if workspace_ids and request.workspace_id not in workspace_ids:
            return False
        if request.actions & ~self.actions:
            return False
        if not accounts_cover(self.accounts, request.accounts):
            return False
        if not self.users.filter(id=user.id).exists():
            return False
        asset_ids = {a.id for a in assets}
        matched = set(self.assets.filter(id__in=asset_ids).values_list('id', flat=True))
        return matched == asset_ids

    def get_date_expired(self, requested: datetime | None) -> datetime | None:
        """Clamp the requested expiration to the rule's maximum validity."""
        if not self.max_days:
            return requested
        limit = timezone.now() + timedelta(days=self.max_days)
        if requested is None or requested > limit:
            return limit
        return requested
