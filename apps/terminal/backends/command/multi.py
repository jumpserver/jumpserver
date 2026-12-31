# -*- coding: utf-8 -*-
#
from collections.abc import Iterable, Iterator
from contextlib import ExitStack
from heapq import merge
from itertools import islice
from operator import attrgetter

from django.db.models import QuerySet

from common.plugins.es import QuerySet as ESQuerySet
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


class MergedCommandPage:
    """A countable, sliceable set of filtered stores for limit/offset pagination."""

    def __init__(self, querysets: Iterable[QuerySet[Command]], descending: bool) -> None:
        self.descending = descending
        self.sources: list[tuple[QuerySet[Command], int]] = []
        order = '-timestamp' if descending else 'timestamp'
        for queryset in querysets:
            # ES count() is capped at the same result window as slicing.
            count = queryset.count()
            if not count:
                continue
            if isinstance(queryset, ESQuerySet):
                queryset = queryset.order_by_fields(order, '_doc')
            else:
                queryset = queryset.order_by(order, 'pk')
            self.sources.append((queryset, count))

    def __len__(self) -> int:
        return sum(count for _, count in self.sources)

    @staticmethod
    def _stream(queryset: QuerySet[Command], offset: int, stop: int, batch_size: int) -> Iterator[Command]:
        for start in range(offset, stop, batch_size):
            end = min(start + batch_size, stop)
            # Iterating explicitly avoids a second ES count via list's length hint.
            rows = list(iter(queryset[start:end]))
            yield from rows
            if len(rows) < end - start:
                break

    def __getitem__(self, page: slice) -> list[Command]:
        start, stop, _ = page.indices(len(self))
        if start >= stop:
            return []
        if len(self.sources) == 1:
            queryset, _ = self.sources[0]
            return list(iter(queryset[start:stop]))

        # Even if every other store comes first, these rows have to precede
        # the page. Skip them in the backend (especially useful for a large
        # database with only a few commands in other stores).
        total = len(self)
        offsets = [max(0, start - (total - count)) for _, count in self.sources]
        skipped = sum(offsets)
        start, stop = start - skipped, stop - skipped
        batch_size = min(stop, 500)
        streams = (
            self._stream(queryset, offset, min(count, offset + stop), batch_size)
            for (queryset, count), offset in zip(self.sources, offsets)
        )
        # The storage order breaks timestamp ties across stores.
        ordered = merge(*streams, key=attrgetter('timestamp'), reverse=self.descending)
        return list(islice(ordered, start, stop))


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
