from types import SimpleNamespace
from unittest.mock import Mock

from django.test import SimpleTestCase

from ops.api.job import JobTemplateViewSet
from ops.mixin import PeriodTaskSerializerMixin


class JobCreateTestCase(SimpleTestCase):
    def test_create_keeps_selected_nodes(self):
        selected_nodes = [object()]
        serializer = Mock(
            validated_data={'nodes': selected_nodes},
            save=Mock(return_value=SimpleNamespace(instant=False, is_revisioned=False)),
        )

        JobTemplateViewSet().perform_create(serializer)

        self.assertEqual(serializer.validated_data['nodes'], selected_nodes)
        serializer.save.assert_called_once_with()

    def test_partial_edit_keeps_existing_schedule(self) -> None:
        task = SimpleNamespace(is_periodic=True, crontab='0 6 * * *', interval=None)
        serializer = PeriodTaskSerializerMixin(task, data={}, partial=True)
        serializer.is_valid(raise_exception=True)
        self.assertEqual(serializer.validated_data, {})

        serializer = PeriodTaskSerializerMixin(task, data={'is_periodic': False}, partial=True)
        serializer.is_valid(raise_exception=True)
        self.assertEqual(serializer.validated_data, {'is_periodic': False, 'crontab': '', 'interval': None})

    def test_invalid_cron_fields_are_rejected_before_registering_with_beat(self) -> None:
        for cron in ('75 28 * * *', '0 12 0 * *', '0 12 * * bad', '0 */0 * * *', '0 0 * *'):
            with self.subTest(cron=cron):
                serializer = PeriodTaskSerializerMixin(data={'is_periodic': True, 'crontab': cron})
                self.assertFalse(serializer.is_valid())
                self.assertIn('crontab', serializer.errors)

    def test_partial_edit_cannot_leave_an_enabled_task_without_a_schedule(self) -> None:
        task = SimpleNamespace(is_periodic=True, crontab='0 6 * * *', interval=None)
        serializer = PeriodTaskSerializerMixin(task, data={'crontab': ''}, partial=True)
        self.assertFalse(serializer.is_valid())
        self.assertIn('is_periodic', serializer.errors)

    def test_enabling_without_a_schedule_does_not_use_the_interval_default(self) -> None:
        serializer = PeriodTaskSerializerMixin(data={'is_periodic': True})
        self.assertFalse(serializer.is_valid())
        self.assertIn('is_periodic', serializer.errors)
