import uuid

from django.db import models

from .client_login_session import ClientLoginSession


class PrivateAccessLease(models.Model):
    """One short-lived network identity per desktop authorization."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.OneToOneField(ClientLoginSession, on_delete=models.CASCADE)
    public_key = models.CharField(max_length=44, unique=True)
    address = models.GenericIPAddressField(protocol='IPv4', unique=True)
    expires_at = models.DateTimeField(db_index=True)
