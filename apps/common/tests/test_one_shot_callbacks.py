from types import SimpleNamespace
from unittest.mock import patch

from django.db import transaction
from django.test import SimpleTestCase

from common.decorators import drain_delayed_callbacks, merge_delay_run
from orgs.utils import get_current_org_id, tmp_to_root_org


class OneShotCallbackTests(SimpleTestCase):
    databases = {'default'}

    def test_only_committed_changes_are_merged_and_nested_jobs_drain(self) -> None:
        # Restore the caller's organization after the mocked lookup is removed.
        self.enterContext(tmp_to_root_org())
        org = SimpleNamespace(pk='first', id='first')
        other = SimpleNamespace(pk='second', id='second')
        result = []

        @merge_delay_run(ttl=30)
        def nested(values: tuple = ()) -> None:
            result.append(('nested', set(values)))

        @merge_delay_run(ttl=30)
        def record(values: tuple = ()) -> None:
            result.append((get_current_org_id(), set(values)))
            nested.delay(values=('published',))

        with patch('orgs.utils.get_current_org', return_value=org) as current, drain_delayed_callbacks():
            record.delay(values=(1,))
            with transaction.atomic():
                record.delay(values=(2, 2))
                with transaction.atomic():
                    record.delay(values=(3,))
                    transaction.set_rollback(True)
            current.return_value = other
            record.delay(values=(4,))
            self.assertEqual(result, [])

        self.assertEqual(result[:2], [('first', {1, 2}), ('second', {4})])
        self.assertIn(('nested', {'published'}), result)

    def test_flush_after_error_preserves_committed_changes(self) -> None:
        result = []

        @merge_delay_run(ttl=30)
        def record(values: tuple = ()) -> None:
            result.extend(values)

        with self.assertRaises(ValueError), drain_delayed_callbacks():
            record.delay(values=(1,))
            with transaction.atomic():
                record.delay(values=(2,))
                raise ValueError
        self.assertEqual(result, [1])
