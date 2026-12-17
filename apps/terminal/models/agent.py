"""Durable identity, ownership and evidence for external Agent operations."""
import uuid
from datetime import timedelta
from typing import TYPE_CHECKING

from django.conf import settings
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from orgs.mixins.models import OrgModelMixin


def agent_oauth_expiry():
    return timezone.now() + timedelta(days=7)


def cascade_oauth_binding(collector, field, sub_objs, using):
    # Delete bindings before their subject: nulling the FK violates the CHECK
    # constraint on backends that cannot defer foreign key constraint checks.
    collector.collect(
        sub_objs, source=field.remote_field.model, source_attr=field.name,
        nullable=False, fail_on_restricted=False,
    )


class AgentApplication(models.Model):
    application = models.OneToOneField(
        'oauth2_provider.Application', on_delete=models.CASCADE, related_name='agent_registration',
    )
    resource = models.URLField(max_length=512)
    date_authorized = models.DateTimeField(null=True)

    class Meta:
        verbose_name = _('Agent application')


class AgentOAuthBinding(models.Model):
    """Bind OAuth subjects to their authorizing user and client."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    application = models.ForeignKey('oauth2_provider.Application', on_delete=models.CASCADE)
    grant = models.OneToOneField(
        'oauth2_provider.Grant', null=True, on_delete=cascade_oauth_binding,
    )
    access_token = models.OneToOneField(
        'oauth2_provider.AccessToken', null=True, on_delete=cascade_oauth_binding,
    )
    refresh_family = models.UUIDField(null=True, unique=True)
    expires_at = models.DateTimeField(default=agent_oauth_expiry, db_index=True)

    class Meta:
        verbose_name = _('Agent OAuth binding')
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(
                        grant__isnull=False, access_token__isnull=True, refresh_family__isnull=True
                    )
                    | models.Q(
                        grant__isnull=True, access_token__isnull=False, refresh_family__isnull=True
                    )
                    | models.Q(
                        grant__isnull=True, access_token__isnull=True, refresh_family__isnull=False
                    )
                ),
                name='agent_oauth_binding_subject',
            )
        ]


class AgentSession(OrgModelMixin):
    if TYPE_CHECKING:
        actions: models.Manager['AgentAction']
        connection_token_id: uuid.UUID | None
        terminal_session_id: uuid.UUID | None

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    user_display = models.CharField(max_length=258, default='', blank=True, editable=False)
    application = models.ForeignKey('oauth2_provider.Application', on_delete=models.PROTECT)
    terminal = models.ForeignKey('terminal.Terminal', on_delete=models.PROTECT)
    connection_token = models.OneToOneField(
        'authentication.ConnectionToken', null=True, on_delete=models.SET_NULL
    )
    requested = models.JSONField(default=dict)
    terminal_session = models.ForeignKey('terminal.Session', null=True, on_delete=models.SET_NULL)
    oauth_token = models.ForeignKey(
        'oauth2_provider.AccessToken', null=True, on_delete=models.SET_NULL
    )
    oauth_family = models.UUIDField(null=True)
    resource = models.URLField(max_length=512)
    idempotency_key = models.CharField(max_length=128)
    request_hash = models.CharField(max_length=64)
    capability = models.UUIDField(default=uuid.uuid4, editable=False)
    status = models.CharField(max_length=32, default='awaiting_approval')
    credentials_released = models.BooleanField(default=False)
    date_created = models.DateTimeField(default=timezone.now)
    date_expires = models.DateTimeField()
    date_closed = models.DateTimeField(null=True)

    def save(self, *args, **kwargs):
        if self._state.adding and self.user_id:
            self.user_display = str(self.user)
        return super().save(*args, **kwargs)

    class Meta:
        verbose_name = _('Agent session')
        constraints = [
            models.UniqueConstraint(
                fields=('org_id', 'user', 'application', 'idempotency_key'),
                name='agent_session_idempotency',
            )
        ]
        ordering = ('-date_created',)


class AgentAction(OrgModelMixin):
    if TYPE_CHECKING:
        session_id: uuid.UUID
        ticket_id: uuid.UUID | None

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(AgentSession, on_delete=models.PROTECT, related_name='actions')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    user_display = models.CharField(max_length=258, default='', blank=True, editable=False)
    application = models.ForeignKey('oauth2_provider.Application', on_delete=models.PROTECT)
    kind = models.CharField(max_length=32)
    idempotency_key = models.CharField(max_length=128)
    request = models.JSONField(default=dict)
    request_hash = models.CharField(max_length=64)
    status = models.CharField(max_length=32, default='accepted')
    cancel_requested = models.BooleanField(default=False)
    ticket = models.ForeignKey('tickets.Ticket', null=True, on_delete=models.PROTECT)
    interactive_token = models.OneToOneField(
        'authentication.ConnectionToken',
        null=True,
        on_delete=models.SET_NULL,
        related_name='agent_interactive_action',
    )
    interactive_session = models.ForeignKey(
        'terminal.Session',
        null=True,
        on_delete=models.SET_NULL,
        related_name='agent_interactive_actions',
    )
    policy_hash = models.CharField(max_length=64, blank=True)
    date_created = models.DateTimeField(default=timezone.now)
    date_started = models.DateTimeField(null=True)
    date_finished = models.DateTimeField(null=True)
    last_sequence = models.PositiveBigIntegerField(default=0)
    evidence_bytes = models.PositiveBigIntegerField(default=0)
    result = models.JSONField(default=dict)

    def save(self, *args, **kwargs):
        if self._state.adding and self.user_id:
            self.user_display = str(self.user)
        return super().save(*args, **kwargs)

    class Meta:
        verbose_name = _('Agent action')
        constraints = [
            models.UniqueConstraint(
                fields=('org_id', 'user', 'application', 'idempotency_key'),
                name='agent_action_idempotency',
            )
        ]
        ordering = ('-date_created',)


class AgentEvent(models.Model):
    event_id = models.UUIDField(primary_key=True, editable=False)
    action = models.ForeignKey(AgentAction, on_delete=models.PROTECT, related_name='events')
    sequence = models.PositiveBigIntegerField()
    state = models.CharField(max_length=32)
    payload = models.JSONField(default=dict)
    payload_hash = models.CharField(max_length=64)
    date_received = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = _('Agent event')
        constraints = [models.UniqueConstraint(
            fields=('action', 'sequence'), name='agent_event_sequence',
        )]
        ordering = ('sequence',)
