"""Inventories: shared target definitions of a workspace.

The definition has the format of a job template's inline targets (see ops.targets):
ungrouped assets and nodes, groups (static assets and nodes plus a selector on nodes,
labels and platforms) with group vars, and global vars. Inventories reference assets,
so they belong to an organization like job templates.
"""
import uuid

from django.db import models
from django.utils.translation import gettext_lazy as _

from ops.const import RevisionResourceType
from orgs.mixins.models import JMSOrgBaseModel
from .revision import WorkspaceResource

__all__ = ['Inventory']


class Inventory(WorkspaceResource, JMSOrgBaseModel):
    revision_type = RevisionResourceType.inventory
    name = models.CharField(max_length=128, verbose_name=_('Name'))
    # {'assets': [id], 'nodes': [id], 'groups': [{'name', 'assets', 'nodes', 'selector', 'vars'}], 'vars': {}}
    definition = models.JSONField(default=dict, blank=True, verbose_name=_('Definition'))
    creator = models.ForeignKey('users.User', verbose_name=_('Creator'), on_delete=models.SET_NULL, null=True)
    comment = models.CharField(max_length=1024, default='', verbose_name=_('Comment'), null=True, blank=True)
    workspace = models.ForeignKey(
        'workspaces.Workspace', null=True, blank=True, on_delete=models.CASCADE, related_name='inventories',
        verbose_name=_('Workspace'),
    )

    workspace_id: 'uuid.UUID | None'

    class Meta:
        verbose_name = _('Inventory')
        unique_together = [('org_id', 'workspace', 'name')]
        ordering = ['name']

    def __str__(self):
        return self.name
