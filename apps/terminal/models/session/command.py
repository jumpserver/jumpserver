from __future__ import unicode_literals

from collections.abc import Iterable
from typing import Any
from uuid import UUID

from django.conf import settings
from django.db import models
from django.db.models.signals import post_save
from django.utils.translation import gettext_lazy as _

from orgs.mixins.models import OrgManager
from terminal.backends.command.models import AbstractSessionCommand


class CommandManager(OrgManager):
    def bulk_create(self, objs: Iterable['Command'], **kwargs: Any) -> list['Command']:
        commands = super().bulk_create(objs, **kwargs)
        if settings.SYSLOG_ENABLE and commands:
            from .session import Session

            # The syslog serializer reads remote_addr on each post_save.
            session_ids = {}
            for sid in {command.session for command in commands}:
                try:
                    session_ids[sid] = UUID(str(sid))
                except ValueError:
                    continue
            sessions = Session.objects.filter(
                id__in=session_ids.values(), org_id__in={command.org_id for command in commands},
            ).values_list('org_id', 'id', 'remote_addr')
            addresses = {(org_id, sid): addr for org_id, sid, addr in sessions}
            for command in commands:
                key = str(command.org_id), session_ids.get(command.session)
                command.remote_addr = addresses.get(key, '')
        for command in commands:
            post_save.send(command.__class__, instance=command, created=True)
        return commands


class Command(AbstractSessionCommand):
    objects = CommandManager()

    @classmethod
    def generate_fake(cls, count=100, org=None):
        import uuid
        import datetime
        from orgs.models import Organization
        from common.utils import random_string

        if not org:
            org = Organization.default()

        d = datetime.datetime.now() - datetime.timedelta(days=1)
        commands = [
            cls(**{
                'user': random_string(6),
                'asset': random_string(10),
                'account': random_string(6),
                'session': str(uuid.uuid4()),
                'input': random_string(16),
                'output': random_string(64),
                'timestamp': int(d.timestamp()),
                'org_id': str(org.id)
            })
            for __ in range(count)
        ]
        cls.objects.bulk_create(commands)
        print(f'Create {len(commands)} commands of org ({org})')

    @classmethod
    def from_dict(cls, d):
        self = cls()
        for k, v in d.items():
            setattr(self, k, v)
        return self

    @classmethod
    def from_multi_dict(cls, l):
        commands = []
        for d in l:
            command = cls.from_dict(d)
            commands.append(command)
        return commands

    @staticmethod
    def get_all_type_queryset_tuple():
        from terminal.models import CommandStorage
        storage_qs = CommandStorage.objects.exclude(name='null')
        return (
            (storage.type, storage.get_command_queryset())
            for storage in storage_qs
            if storage.is_valid()
        )

    class Meta:
        db_table = "terminal_command"
        ordering = ('-timestamp',)
        verbose_name = _('Command record')
        indexes = [
            models.Index(fields=['timestamp', 'org_id'], name='idx_timestamp_org'),
        ]
