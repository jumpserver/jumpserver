import os

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from common.db.models import JMSBaseModel
from ops.const import LibraryResourceType

__all__ = ['LibraryItem']


class LibraryItem(JMSBaseModel):
    """A published revision of a script, project or job template, shared by all organizations.

    It is a snapshot (see ops.library): later changes to the source do not affect it,
    and copies made from it are independent resources of the target workspace.
    """
    name = models.CharField(max_length=128, verbose_name=_('Name'))
    resource_type = models.CharField(
        max_length=16, choices=LibraryResourceType.choices, verbose_name=_('Resource type'),
    )
    comment = models.TextField(default='', blank=True, verbose_name=_('Comment'))
    content = models.JSONField(default=dict, verbose_name=_('Content'))
    source_workspace = models.ForeignKey(
        'workspaces.Workspace', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        verbose_name=_('Source workspace'),
    )
    source_id = models.UUIDField(null=True, blank=True, verbose_name=_('Source'))
    source_revision = models.PositiveIntegerField(null=True, blank=True, verbose_name=_('Source revision'))
    publisher = models.ForeignKey(
        'users.User', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        verbose_name=_('Publisher'),
    )
    copies = models.IntegerField(default=0, verbose_name=_('Copies'))

    class Meta:
        verbose_name = _('Template market item')
        unique_together = [('resource_type', 'name')]
        ordering = ['name']

    def __str__(self) -> str:
        return self.name

    @property
    def work_dir(self) -> str:
        """Files of a project snapshot, or of the project a job template item bundles."""
        return os.path.join(settings.DATA_DIR, 'ops', 'library', str(self.id))
