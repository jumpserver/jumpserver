from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Barrier
from unittest.mock import patch

from django.test import TestCase

from audits.const import ActivityChoices
from audits.models import ActivityLog
from audits.signal_handlers.activity_log import create_activities
from orgs.models import Organization
from orgs.utils import get_current_org_id, tmp_to_root_org


class ActivityBatchTests(TestCase):
    def test_overlapping_writes_have_separate_batches(self) -> None:
        org = Organization.default()
        writing = Barrier(2, timeout=5)

        def insert(rows: list[ActivityLog], ignore_conflicts: bool) -> None:
            self.assertTrue(ignore_conflicts)
            writing.wait()
            self.assertEqual(len(rows), 1)
            self.assertEqual(str(get_current_org_id()), str(org.pk))
            self.assertEqual(rows[0].resource_id, rows[0].detail_id)

        with (
            patch('audits.signal_handlers.activity_log.safe_atomic_db_connection', nullcontext),
            patch.object(ActivityLog.objects, 'bulk_create', side_effect=insert) as save,
            ThreadPoolExecutor(2) as executor,
        ):
            writes = [
                executor.submit(create_activities, [tag], 'task', tag, ActivityChoices.task, org.pk)
                for tag in ('one', 'two')
            ]
            for write in writes:
                write.result()
        self.assertCountEqual([call.args[0][0].resource_id for call in save.call_args_list], ['one', 'two'])

    def test_failure_does_not_leave_rows_for_a_later_call(self) -> None:
        org = Organization.default()
        with (
            tmp_to_root_org(),
            patch.object(ActivityLog.objects, 'bulk_create', side_effect=RuntimeError('failed write')),
            self.assertRaisesRegex(RuntimeError, 'failed write'),
        ):
            create_activities(['stale'], 'task', 'failed', ActivityChoices.task, org.pk)

        with (
            tmp_to_root_org(),
            patch.object(ActivityLog.objects, 'bulk_create', wraps=ActivityLog.objects.bulk_create) as save,
        ):
            create_activities((str(i) for i in range(51)), 'task', 'next', ActivityChoices.task, org.pk)
            self.assertEqual([len(call.args[0]) for call in save.call_args_list], [50, 1])
            self.assertEqual(get_current_org_id(), Organization.ROOT_ID)
            rows = ActivityLog.objects.filter(detail_id__in=['failed', 'next'])
            self.assertEqual(rows.count(), 51)
            self.assertFalse(rows.exclude(detail_id='next', org_id=org.pk).exists())
