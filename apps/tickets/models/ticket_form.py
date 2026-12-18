from django.db import models
from django.utils.translation import gettext_lazy as _

from common.db.models import JMSBaseModel
from tickets.plugins import ticket_type_choices

__all__ = ['TicketForm']


class TicketForm(JMSBaseModel):
    """Editable, private input for a future request, without approval state."""

    class Kind(models.TextChoices):
        draft = 'draft', _('Draft')
        template = 'template', _('Template')

    owner = models.ForeignKey('users.User', on_delete=models.CASCADE, related_name='ticket_forms')
    org_id = models.CharField(max_length=36, db_index=True)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    name = models.CharField(max_length=256, blank=True)
    title = models.CharField(max_length=256, blank=True)
    type = models.CharField(max_length=64, choices=ticket_type_choices)
    workflow = models.ForeignKey('Workflow', null=True, blank=True, on_delete=models.SET_NULL)
    request_data = models.JSONField(default=dict, blank=True)
    schema_version = models.PositiveIntegerField(default=1)
    source_ticket_id = models.UUIDField(null=True, blank=True)

    class Meta:
        default_permissions = ()
        ordering = ('-date_updated', 'id')
        indexes = [models.Index(fields=['owner', 'kind', '-date_updated'], name='tickets_form_owner_kind_date')]
        verbose_name = _('Ticket form')
