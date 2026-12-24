# -*- coding: utf-8 -*-
#
from contextlib import ExitStack

from terminal.backends import TYPE_ENGINE_MAPPING
from terminal.const import CommandStorageType
from terminal.models import Command, CommandStorage
from .base import CommandBase
from .es import CommandStore as ESCommandStore


def count_session_commands(session_id: str, org_id: str) -> int:
    # Include server fallback writes even when the component normally uses ES.
    total = Command.objects.filter(session=session_id, org_id=org_id).count()
    storages = CommandStorage.objects.exclude(type__in=[CommandStorageType.server, CommandStorageType.null])
    # Unlike the best-effort list API, a repair must fail if any store is unavailable.
    with ExitStack() as clients:
        clusters: dict[str, tuple[ESCommandStore, set[str]]] = {}
        for storage in storages:
            if storage.type not in TYPE_ENGINE_MAPPING:
                raise ValueError('Unsupported command storage')
            store = ESCommandStore(storage.config)
            clients.callback(store.es.close)
            cluster = store.es.info()['cluster_uuid']
            if not cluster or cluster == '_na_' or not store.query_index:
                raise ValueError('Unknown Elasticsearch cluster or index')
            # One query per cluster counts overlapping aliases only once.
            _, indices = clusters.setdefault(cluster, (store, set()))
            indices.add(store.query_index)
        for store, indices in clusters.values():
            total += store.count_session(session_id, org_id, indices)
    return total


class CommandStore(CommandBase):
    def __init__(self, storage_list):
        self.storage_list = storage_list

    def filter(self, **kwargs):
        if len(self.storage_list) == 1:
            storage = list(self.storage_list)[0]
            queryset = storage.filter(**kwargs)
            return queryset

        queryset = []
        for storage in self.storage_list:
            queryset.extend(storage.filter(**kwargs))
        return sorted(queryset, key=lambda command: command.timestamp, reverse=True)

    def count(self, **kwargs):
        amount = 0
        for storage in self.storage_list:
            amount += storage.count(**kwargs)
        return amount

    def save(self, command):
        pass

    def bulk_save(self, commands):
        pass
