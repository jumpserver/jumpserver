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
