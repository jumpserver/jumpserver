from datetime import timedelta
from unittest.mock import patch
from uuid import UUID

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from orgs.models import Organization
from orgs.utils import tmp_to_org, tmp_to_root_org
from terminal.models import Session, Task
from terminal.tasks import clean_orphan_session


@override_settings(CACHES={'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}})
class OrphanSessionTests(TestCase):
    def setUp(self) -> None:
        self.enterContext(tmp_to_root_org())
        self.first_org, self.second_org = Organization.objects.bulk_create([
            Organization(name='First cleanup test org'), Organization(name='Second cleanup test org'),
        ])
        Organization.expire_orgs_mapping()
        self.addCleanup(Organization.expire_orgs_mapping)
        self.now = timezone.now()
        self.old = self.now - timedelta(minutes=10)

    def test_heartbeats_grace_and_close_signals_across_orgs(self) -> None:
        live, new, stale, closed = Session.objects.bulk_create([
            Session(org_id=self.first_org.id, date_start=self.old),
            Session(org_id=self.first_org.id, date_start=self.now),
            Session(org_id=self.second_org.id, date_start=self.old),
            Session(org_id=self.second_org.id, date_start=self.old, is_finished=True, date_end=self.old),
        ])
        Task.objects.bulk_create([Task(name='kill_session', args=str(s.pk)) for s in (live, new, stale, closed)])
        prior = Task.objects.bulk_create([
            Task(name='kill_session', args=str(live.pk), is_finished=True, date_finished=self.old),
        ])[0]
        Session.set_sessions_active([live.pk])
        Session.lock_session(stale.pk)
        with (
            tmp_to_org(self.first_org),
            patch.object(Session, 'compute_command_amount', return_value=7) as count_commands,
            patch('orgs.signal_handlers.cache.OrgResourceStatisticsCache') as stats,
        ):
            clean_orphan_session.run()
        count_commands.assert_called_once()
        self.assertEqual([call.args[0].pk for call in stats.call_args_list], [self.second_org.pk, Organization.ROOT_ID])
        self.assertEqual(stats.return_value.expire.call_count, 2)
        stale.refresh_from_db()
        self.assertTrue(stale.is_finished)
        self.assertIsNotNone(stale.date_end)
        self.assertEqual(stale.cmd_amount, 7)
        self.assertIsNone(cache.get(Session.LOCK_CACHE_KEY_PREFIX.format(stale.pk)))
        self.assertEqual(set(Session.get_active_sessions().values_list('pk', flat=True)), {live.pk, new.pk})
        self.assertEqual(list(Task.objects.filter(is_finished=False).values_list('args', flat=True)), [str(closed.pk)])
        prior.refresh_from_db()
        self.assertEqual(prior.date_finished, self.old)

    def test_heartbeat_and_completion_after_batch_lookup_are_preserved(self) -> None:
        late, completed = Session.objects.bulk_create([
            Session(org_id=self.first_org.pk, date_start=self.old),
            Session(org_id=self.first_org.pk, date_start=self.old),
        ])

        def receive_updates(session_ids: list[UUID]) -> set[UUID]:
            self.assertEqual(set(session_ids), {late.pk, completed.pk})
            Session.set_sessions_active([late.pk])
            Session.objects.filter(pk=completed.pk).update(is_finished=True, date_end=self.old)
            return set()

        with patch.object(Session, 'get_session_ids_with_heartbeat', side_effect=receive_updates):
            clean_orphan_session.run()
        late.refresh_from_db()
        completed.refresh_from_db()
        self.assertFalse(late.is_finished)
        self.assertIsNone(late.date_end)
        self.assertEqual(completed.date_end, self.old)

    def test_active_sessions_use_one_task_update_and_cache_lookup_per_page(self) -> None:
        sessions = Session.objects.bulk_create([
            Session(org_id=self.first_org.pk, date_start=self.old) for _ in range(5)
        ])
        Session.set_sessions_active([s.pk for s in sessions])
        with (
            patch('terminal.tasks.ORPHAN_SESSION_BATCH_SIZE', 2),
            patch.object(cache, 'get_many', wraps=cache.get_many) as lookup,
            patch.object(Session, 'is_active', side_effect=AssertionError('Unexpected individual heartbeat read')),
            CaptureQueriesContext(connection) as queries,
        ):
            clean_orphan_session.run()
        self.assertEqual([len(call.args[0]) for call in lookup.call_args_list], [2, 2, 1])
        self.assertEqual(sum(q['sql'].startswith('UPDATE') for q in queries), 3)
