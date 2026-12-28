import os.path
import uuid

from django.conf import settings
from django.db import models
from django.utils.translation import gettext_lazy as _
from private_storage.fields import PrivateFileField

from common.db.models import JMSBaseModel
from ops.const import GitRefType, GitSyncStatus, ProjectSourceType, RevisionResourceType
from ops.exception import PlaybookNoValidEntry
from .revision import WorkspaceResource

dangerous_keywords = (
    'hosts:localhost',
    'hosts:127.0.0.1',
    'hosts:::1',
    'delegate_to:localhost',
    'delegate_to:127.0.0.1',
    'delegate_to:::1',
    'local_action',
    'connection:local',
    'ansible_connection'
)


class Project(WorkspaceResource, JMSBaseModel):
    revision_type = RevisionResourceType.project
    entry_filenames = ('main.yml', 'main.yaml', 'main')

    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    name = models.CharField(max_length=128, verbose_name=_('Name'), null=True)
    KIND_CHOICES = [('playbook', _('Playbook')), ('script', _('Script'))]
    kind = models.CharField(max_length=16, choices=KIND_CHOICES,
                            default='playbook', verbose_name=_('Type'))
    default_entry = models.CharField(max_length=128, default='', blank=True, verbose_name=_('Default entry'))
    path = PrivateFileField(upload_to='playbooks/')
    creator = models.ForeignKey('users.User', verbose_name=_("Creator"), on_delete=models.SET_NULL, null=True)
    comment = models.CharField(max_length=1024, default='', verbose_name=_('Comment'), null=True, blank=True)
    workspace = models.ForeignKey(
        'workspaces.Workspace', null=True, blank=True, on_delete=models.CASCADE, related_name='projects',
        verbose_name=_('Workspace'),
    )
    # Git projects (ops.git_sync): files come from a repository, and each new commit
    # a sync finds is published as a revision. Chosen at creation, never changed.
    source_type = models.CharField(
        max_length=16, choices=ProjectSourceType.choices, default=ProjectSourceType.builtin,
        verbose_name=_('Source type'),
    )
    git_url = models.CharField(max_length=1024, default='', blank=True, verbose_name=_('Git URL'))
    git_ref_type = models.CharField(
        max_length=16, choices=GitRefType.choices, default=GitRefType.branch, blank=True,
        verbose_name=_('Git ref type'),
    )
    git_ref = models.CharField(max_length=255, default='', blank=True, verbose_name=_('Git ref'))
    # Deleting a credential a project syncs with fails until the project stops using it.
    git_credential = models.ForeignKey(
        'ops.Credential', null=True, blank=True, on_delete=models.RESTRICT, related_name='git_projects',
        verbose_name=_('Git credential'),
    )
    sync_before_run = models.BooleanField(default=False, verbose_name=_('Sync before run'))
    git_commit = models.CharField(max_length=64, default='', blank=True, verbose_name=_('Git commit'))
    last_synced_at = models.DateTimeField(null=True, blank=True, verbose_name=_('Last synced at'))
    sync_status = models.CharField(
        max_length=16, choices=GitSyncStatus.choices, default=GitSyncStatus.never, verbose_name=_('Sync status'),
    )
    sync_error = models.TextField(default='', blank=True, verbose_name=_('Sync error'))
    # known_hosts lines of the SSH server, recorded by the first sync.
    git_host_key = models.TextField(default='', blank=True, verbose_name=_('Git host key'))

    def __str__(self):
        return self.name

    def check_dangerous_keywords(self):
        result = []
        for root, dirs, files in os.walk(self.work_dir):
            for f in files:
                try:
                    if str(f).endswith('.yml') or str(f).endswith('.yaml'):
                        path = os.path.join(root, f)
                        if os.path.islink(path):
                            continue
                        lines = self.search_keywords(path)
                        relative = os.path.relpath(path, self.work_dir)
                        for line in lines:
                            result.append({'file': relative, 'line': line[0], 'keyword': line[1]})
                # 遇到无法读取的文件，跳过
                except (UnicodeEncodeError, UnicodeDecodeError):
                    continue

        return result

    @staticmethod
    def search_keywords(file):
        result = []
        with open(file, 'r') as f:
            for line_num, line in enumerate(f):
                for keyword in dangerous_keywords:
                    clear_line = line.replace(' ', '') \
                        .replace('\n', '') \
                        .replace('\r', '') \
                        .replace('\t', '') \
                        .replace('\'', '') \
                        .replace('\"', '') \
                        .replace('\v', '')
                    if keyword in clear_line:
                        result.append((line_num, keyword))
            return result

    @property
    def entry(self) -> str:
        from ops.playbook_entry import PlaybookEntryError
        try:
            return os.path.join(self.work_dir, self.resolve_entry())
        except PlaybookEntryError as exc:
            raise PlaybookNoValidEntry from exc

    def resolve_entry(self, entry: str = '') -> str:
        """The entry file a run uses, relative to the project; see ops.playbook_entry."""
        from ops.playbook_entry import PlaybookEntryError, check_script_name, project_entries, resolve_entry
        selected = entry or self.default_entry
        if not selected:
            selected, _entries = project_entries(self.work_dir, self.kind)
        if self.kind == 'script':
            if not selected:
                raise PlaybookEntryError(_('Choose an entry file'))
            return check_script_name(selected)
        return resolve_entry(self.work_dir, '' if selected == 'main' else selected)

    @property
    def is_git(self) -> bool:
        return self.source_type == ProjectSourceType.git

    @property
    def manifest(self) -> dict | None:
        if self.is_git and self.latest_revision:
            return self.latest_revision.content.get('manifest')
        return None

    @property
    def draft_dir(self) -> str:
        """The working directory users edit."""
        return os.path.join(settings.DATA_DIR, "ops", "playbook", self.id.__str__())

    @property
    def work_dir(self):
        # Runs of a published revision see its file snapshot (ops.revisions.project_view).
        return getattr(self, '_snapshot_dir', None) or self.draft_dir

    class Meta:
        unique_together = [('workspace', 'name')]
        verbose_name = _("Playbook project")
        ordering = ['date_created']
