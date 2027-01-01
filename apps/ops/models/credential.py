"""Credentials and variable sets: workspace resources that job templates bind.

Neither has revisions: a template revision refers to them by id and runs read their
current values, so rotating a secret needs no publish. Secret values are encrypted at
rest and never returned by the API.
"""
import uuid

from django.db import models
from django.utils.translation import gettext_lazy as _

from common.db.fields import EncryptJsonDictTextField
from common.db.models import JMSBaseModel

__all__ = ['Credential', 'CredentialKind', 'VariableSet', 'JobTemplateVariableSet', 'JobTemplateCredential']


class CredentialKind(models.TextChoices):
    username_password = 'username_password', _('Username and password')
    ssh_key = 'ssh_key', _('SSH private key')
    git = 'git', _('Git')
    http_token = 'http_token', _('HTTP token')
    vault = 'vault', _('Ansible Vault')
    generic = 'generic', _('Generic')


class Credential(JMSBaseModel):
    # The operate log diffs a fingerprint of these and shows ****** instead.
    _OPERATE_LOG_SECRET_FIELDS = ('inputs',)
    name = models.CharField(max_length=128, verbose_name=_('Name'))
    group = models.CharField(max_length=128, blank=True, default='', verbose_name=_('Group'))
    kind = models.CharField(max_length=32, choices=CredentialKind.choices, verbose_name=_('Kind'))
    # Every input, secret or not, is encrypted; see ops.credentials for the fields of each kind.
    inputs = EncryptJsonDictTextField(default=dict, blank=True, verbose_name=_('Inputs'))
    # {'env': {NAME: field}, 'extra_vars': {name: field}, 'file_env': {...}, 'file_extra_vars': {...}}
    injectors = models.JSONField(default=dict, blank=True, verbose_name=_('Injectors'))
    creator = models.ForeignKey('users.User', verbose_name=_('Creator'), on_delete=models.SET_NULL, null=True)
    comment = models.CharField(max_length=1024, default='', verbose_name=_('Comment'), null=True, blank=True)
    workspace = models.ForeignKey(
        'workspaces.Workspace', null=True, blank=True, on_delete=models.CASCADE, related_name='credentials',
        verbose_name=_('Workspace'),
    )

    workspace_id: 'uuid.UUID | None'

    class Meta:
        verbose_name = _('Credential')
        unique_together = [('workspace', 'name')]
        ordering = ['name']

    def __str__(self):
        return self.name


class VariableSet(JMSBaseModel):
    _OPERATE_LOG_SECRET_FIELDS = ('secret_values',)
    name = models.CharField(max_length=128, verbose_name=_('Name'))
    group = models.CharField(max_length=128, blank=True, default='', verbose_name=_('Group'))
    # Ordered [{'name', 'value', 'secret'}]; secret items keep '' here and their value in `secret_values`.
    variables = models.JSONField(default=list, blank=True, verbose_name=_('Variables'))
    secret_values = EncryptJsonDictTextField(default=dict, blank=True, verbose_name=_('Secret values'))
    creator = models.ForeignKey('users.User', verbose_name=_('Creator'), on_delete=models.SET_NULL, null=True)
    comment = models.CharField(max_length=1024, default='', verbose_name=_('Comment'), null=True, blank=True)
    workspace = models.ForeignKey(
        'workspaces.Workspace', null=True, blank=True, on_delete=models.CASCADE, related_name='variable_sets',
        verbose_name=_('Workspace'),
    )

    workspace_id: 'uuid.UUID | None'

    class Meta:
        verbose_name = _('Variable set')
        unique_together = [('workspace', 'name')]
        ordering = ['name']

    def __str__(self):
        return self.name

    def resolved(self) -> tuple[dict, set]:
        """The run values by name, and the names of the secret ones."""
        secrets = self.secret_values if isinstance(self.secret_values, dict) else {}
        values, secret_names = {}, set()
        for item in self.variables or []:
            name = item.get('name')
            if not name:
                continue
            if item.get('secret'):
                values[name] = secrets.get(name, '')
                secret_names.add(name)
            else:
                values[name] = item.get('value', '')
                secret_names.discard(name)
        return values, secret_names


# Bound resources cannot be deleted while a template draft uses them (RESTRICT), but
# they go with their workspace, which also deletes the templates.
class JobTemplateVariableSet(models.Model):
    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    job_template = models.ForeignKey(
        'ops.JobTemplate', on_delete=models.CASCADE, related_name='variable_set_links',
    )
    variable_set = models.ForeignKey(VariableSet, on_delete=models.RESTRICT, related_name='template_links')
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['order']
        unique_together = [('job_template', 'variable_set')]


class JobTemplateCredential(models.Model):
    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    job_template = models.ForeignKey(
        'ops.JobTemplate', on_delete=models.CASCADE, related_name='credential_links',
    )
    credential = models.ForeignKey(Credential, on_delete=models.RESTRICT, related_name='template_links')

    class Meta:
        unique_together = [('job_template', 'credential')]
