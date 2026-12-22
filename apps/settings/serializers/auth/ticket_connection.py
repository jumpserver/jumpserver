from types import SimpleNamespace

from rest_framework import serializers


class TicketConnectionSettings(serializers.Serializer):
    connection_channel: str
    TICKET_CONNECTION = serializers.SerializerMethodField()

    def get_TICKET_CONNECTION(self, obj: dict) -> str:
        from tickets.chat.channels import status
        updated = getattr(self, '_validated_data', {})
        return status(self.connection_channel, SimpleNamespace(**{**obj, **updated}))
