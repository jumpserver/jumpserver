"""Shared heartbeat payload without importing the terminal API serializers."""

from rest_framework import serializers

from .models import Status


class StatSerializer(serializers.ModelSerializer):
    sessions = serializers.ListSerializer(
        child=serializers.UUIDField(),
        write_only=True
    )
    command_amounts = serializers.DictField(
        child=serializers.IntegerField(min_value=0, max_value=2**31 - 1), write_only=True, required=False,
    )

    class Meta:
        model = Status
        fields_mini = ['id']
        fields_write_only = ['sessions', 'command_amounts']
        fields_small = fields_mini + fields_write_only + [
            'cpu_load', 'memory_used', 'disk_used',
            'session_online', 'date_created'
        ]
        fields_fk = ['terminal']
        fields = fields_small + fields_fk
        extra_kwargs = {
            "cpu_load": {'default': 0},
            "memory_used": {'default': 0},
            "disk_used": {'default': 0},
        }

    def create(self, validated_data: dict) -> Status:
        sessions = validated_data.pop('sessions', [])
        amounts = validated_data.pop('command_amounts', {})
        if sessions:
            validated_data['terminal'].update_session_heartbeat(sessions, amounts)
        return super().create(validated_data)
