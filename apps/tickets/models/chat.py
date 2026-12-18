import uuid

from django.db import models


class TicketChatCard(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task = models.ForeignKey('ApprovalTask', on_delete=models.CASCADE, related_name='chat_cards')
    channel = models.CharField(max_length=12)
    application = models.CharField(max_length=64)
    recipient = models.CharField(max_length=255)
    message_id = models.CharField(max_length=255, default='')
    conversation = models.CharField(max_length=255, default='')
    pending_click = models.JSONField(null=True)
    updated_state = models.CharField(max_length=16, default='')

    class Meta:
        default_permissions = ()
        constraints = [models.UniqueConstraint(fields=['task', 'channel'], name='unique_ticket_task_channel')]
