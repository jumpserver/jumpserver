import os
import uuid
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _

from common.db.models import JMSBaseModel
from ops.const import RevisionResourceType

__all__ = ['ResourceRevision', 'WorkspaceResource', 'project_revision_dir']


def project_revision_dir(project_id, version: int) -> str:
    """The file snapshot of a published project revision."""
    return os.path.join(settings.DATA_DIR, 'ops', 'projects', str(project_id), 'rev', str(int(version)))


class ResourceRevision(JMSBaseModel):
    """A published, immutable version of a script, project or job template.

    `content` is the canonical JSON of what runs; publishing content whose hash
    equals the latest revision's creates no new revision. Project files live in
    `project_revision_dir`, and `content['files']` maps their paths to SHA-256.
    """
    resource_type = models.CharField(
        max_length=32, choices=RevisionResourceType.choices, verbose_name=_('Resource type'),
    )
    resource_id = models.UUIDField(db_index=True, verbose_name=_('Resource'))
    version = models.PositiveIntegerField(verbose_name=_('Version'))
    content = models.JSONField(default=dict, verbose_name=_('Content'))
    content_hash = models.CharField(max_length=64, verbose_name=_('Content hash'))
    changelog = models.TextField(default='', blank=True, verbose_name=_('Changelog'))
    # Size and mtime of the project files at publish time, so drafts can be compared
    # without hashing unchanged files. Not part of the content.
    file_stats = models.JSONField(default=dict, blank=True, verbose_name=_('File stats'))
    creator = models.ForeignKey(
        'users.User', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        verbose_name=_('Creator'),
    )

    class Meta:
        verbose_name = _('Resource revision')
        unique_together = [('resource_type', 'resource_id', 'version')]
        ordering = ['resource_type', 'resource_id', '-version']

    def __str__(self):
        return f'{self.resource_type}:{self.resource_id}@{self.version}'

    @property
    def snapshot_dir(self) -> str:
        return project_revision_dir(self.resource_id, self.version)

    @property
    def code_version(self) -> int | None:
        if self.resource_type != RevisionResourceType.job_template:
            return None
        return self.content.get('code_version')

    @property
    def commit(self) -> str | None:
        """The commit of a Git project revision."""
        git = (self.content or {}).get('git') if isinstance(self.content, dict) else None
        return git.get('commit') if isinstance(git, dict) else None


class WorkspaceResource(models.Model):
    """A workspace resource edited as a draft and run from published revisions.

    The model's own fields (and its Variable rows) are the draft; see ops.revisions.
    Concrete models keep their `workspace` and `creator` fields, whose reverse names
    predate this base.
    """
    if TYPE_CHECKING:
        workspace_id: 'uuid.UUID | None'
        creator_id: 'uuid.UUID | None'
        latest_revision_id: 'uuid.UUID | None'

    revision_type: str = ''
    latest_revision = models.ForeignKey(
        'ops.ResourceRevision', null=True, blank=True, on_delete=models.SET_NULL, related_name='+',
        verbose_name=_('Latest revision'),
    )

    class Meta:
        abstract = True
