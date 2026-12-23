from django.db import models
from django.utils.translation import gettext_lazy as _

from common.db.fields import EncryptTextField
from common.db.models import JMSBaseModel
from ops.const import FieldType


class Variable(JMSBaseModel):
    name = models.CharField(max_length=1024, verbose_name=_('Name'), null=True)
    var_name = models.CharField(
        max_length=1024, null=True, verbose_name=_('Variable name'),
        help_text=_("The variable name used in the script will have a fixed prefix jms_ added to the input variable "
                    "name. For example, if the input variable name is name, the resulting environment variable will "
                    "be jms_name, and it can be referenced in the script using {{ jms_name }}")
    )
    default_value = models.CharField(max_length=2048, verbose_name=_('Default Value'), null=True)
    creator = models.ForeignKey('users.User', verbose_name=_("Creator"), on_delete=models.SET_NULL, null=True)
    type = models.CharField(max_length=64, default=FieldType.text, verbose_name=_('Variable type'))
    tips = models.CharField(max_length=1024, default='', verbose_name=_('Tips'), null=True, blank=True)
    required = models.BooleanField(default=False, verbose_name=_('Required'))
    extra_args = models.JSONField(default=dict, verbose_name=_('ExtraVars'))
    group = models.CharField(max_length=128, default='', blank=True, verbose_name=_('Group'))
    # The default value of secret parameters; never returned by the API.
    secret_default = EncryptTextField(null=True, blank=True, verbose_name=_('Secret default value'))
    project = models.ForeignKey(
        'ops.Project', verbose_name=_("Playbook project"), null=True, on_delete=models.CASCADE, related_name='variable'
    )
    script = models.ForeignKey(
        'ops.Script', verbose_name=_("Script"), null=True, on_delete=models.CASCADE, related_name='variable'
    )
    job_template = models.ForeignKey('ops.JobTemplate', verbose_name=_("Job template"), null=True, on_delete=models.CASCADE,
                            related_name='variable')

    def __str__(self):
        return self.name

    @property
    def is_secret(self) -> bool:
        return self.type == FieldType.secret

    @property
    def has_secret_default(self) -> bool:
        return self.is_secret and bool(self.secret_default)

    @property
    def form_data(self) -> dict:
        from ops.parameters import typed_default

        return {
            'var_name': self.var_name,
            'label': self.name,
            'help_text': self.tips,
            'read_only': False,
            'required': self.required,
            'type': self.type,
            'write_only': self.is_secret,
            # Secret defaults stay on the server; `has_default` says one is set.
            'default': None if self.is_secret else typed_default(self),
            'has_default': self.has_secret_default if self.is_secret else bool(self.default_value),
            'group': self.group,
            'extra_args': self.extra_args,
        }

    class Meta:
        verbose_name = _("Variable")
        ordering = ['date_created']
