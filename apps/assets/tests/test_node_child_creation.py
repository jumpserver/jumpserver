import uuid

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from assets.models import Node
from orgs.models import Organization
from orgs.utils import tmp_to_org


def _updates_full_value(queries: list[dict[str, str]]) -> bool:
    return any(
        query['sql'].lstrip().upper().startswith('UPDATE')
        and 'full_value' in query['sql']
        for query in queries
    )


class NodeChildCreationTests(APITestCase):
    def _assert_no_tree_rewrite(self, queries: list[dict[str, str]]) -> None:
        self.assertFalse(any(
            ' LIKE ' in query['sql'] for query in queries
        ))
        self.assertFalse(_updates_full_value(queries))

    def test_sibling_creation_keeps_paths_and_does_not_rewrite_the_tree(self) -> None:
        org = Organization.default()
        with tmp_to_org(org):
            root = Node.org_root()
            parent = root.create_child('Parent')
            child = parent.create_child('Child')
            grandchild = child.create_child('Grandchild')
            self.assertEqual(child.full_value, f'{root.full_value}/Parent/Child')
            self.assertEqual(
                grandchild.full_value, f'{root.full_value}/Parent/Child/Grandchild'
            )

            with CaptureQueriesContext(connection) as early:
                parent.create_child('Early')
            with CaptureQueriesContext(connection) as later:
                for index in range(20):
                    parent.create_child(f'Later {index}')

            self.assertGreater(len(early), 0)
            self.assertLessEqual(len(later), len(early) * 20)
            self._assert_no_tree_rewrite(later.captured_queries)
            created = {
                node.value: node.full_value
                for node in parent.get_children()
            }
            self.assertEqual(created['Child'], f'{parent.full_value}/Child')
            self.assertEqual(created['Later 19'], f'{parent.full_value}/Later 19')

            parent.value = 'Renamed'
            parent.save()
            parent.refresh_from_db()
            renamed = parent.get_children().get(value='Child')
            self.assertEqual(renamed.full_value, f'{parent.full_value}/Child')
            grandchild.refresh_from_db()
            self.assertEqual(
                grandchild.full_value, f'{parent.full_value}/Child/Grandchild'
            )
            untouched = parent.get_children().get(value='Later 0')
            self.assertEqual(untouched.full_value, f'{parent.full_value}/Later 0')

            other = root.create_child('Other')
            child.parent = other
            child.refresh_from_db()
            grandchild.refresh_from_db()
            self.assertEqual(child.parent_key, other.key)
            self.assertEqual(child.full_value, f'{other.full_value}/Child')
            self.assertEqual(grandchild.parent_key, child.key)
            self.assertEqual(
                grandchild.full_value, f'{other.full_value}/Child/Grandchild'
            )

    def test_interleaved_parent_instances_do_not_collide_or_use_stale_path(self) -> None:
        org = Organization.default()
        with tmp_to_org(org):
            root = Node.org_root()
            parent = root.create_child('Parent')
            first = parent.create_child('First')

            fresh_parent = Node.objects.get(pk=parent.pk)
            second = fresh_parent.create_child('Second')
            fresh_parent.value = 'RenamedParent'
            fresh_parent.save()

            third = parent.create_child('Third')

            self.assertEqual(len({first.key, second.key, third.key}), 3)
            self.assertEqual(third.full_value, f'{root.full_value}/RenamedParent/Third')

    def test_direct_node_create_does_not_rewrite_tree(self) -> None:
        org = Organization.default()
        with tmp_to_org(org):
            root = Node.org_root()
            root.create_child('Existing')

            with CaptureQueriesContext(connection) as captured:
                key = root.get_next_child_key()
                node = Node.objects.create(key=key, value='Direct')

            self._assert_no_tree_rewrite(captured.captured_queries)
            self.assertEqual(node.parent_key, root.key)
            self.assertEqual(node.full_value, f'{root.full_value}/Direct')

    def test_save_update_fields_rebuilds_only_when_path_fields_change(self) -> None:
        org = Organization.default()
        with tmp_to_org(org):
            root = Node.org_root()
            parent = root.create_child('Parent')
            child = parent.create_child('Child')

            with CaptureQueriesContext(connection) as non_path:
                parent.assets_amount = 5
                parent.save(update_fields=['assets_amount'])
            self._assert_no_tree_rewrite(non_path.captured_queries)

            with CaptureQueriesContext(connection) as positional_non_path:
                parent.assets_amount = 6
                parent.save(False, False, None, ['assets_amount'])
            self._assert_no_tree_rewrite(positional_non_path.captured_queries)

            parent.value = 'PartialRename'
            parent.save(update_fields=(field for field in ('value',)))
            parent.refresh_from_db()
            child.refresh_from_db()
            self.assertEqual(parent.full_value, f'{root.full_value}/PartialRename')
            self.assertEqual(child.full_value, f'{root.full_value}/PartialRename/Child')

            other = root.create_child('Other')
            child.key = other.get_next_child_key()
            child.save(update_fields=['key'])
            child.refresh_from_db()
            self.assertEqual(child.parent_key, other.key)
            self.assertEqual(child.full_value, f'{other.full_value}/Child')

            child.key = parent.get_next_child_key()
            child.save(False, False, None, ['key'])
            child.refresh_from_db()
            self.assertEqual(child.parent_key, parent.key)
            self.assertEqual(child.full_value, f'{parent.full_value}/Child')

    def test_force_update_on_new_instance_refreshes_descendants_and_force_insert_skips(self) -> None:
        org = Organization.default()
        with tmp_to_org(org):
            root = Node.org_root()
            parent = root.create_child('Parent')
            child = parent.create_child('Child')

            detached = Node(
                id=parent.pk,
                key=parent.key,
                value='DetachedRename',
                org_id=parent.org_id,
            )
            detached.save(force_update=True, update_fields=['value'])
            child.refresh_from_db()
            self.assertEqual(child.full_value, f'{root.full_value}/DetachedRename/Child')

            clone = Node.objects.get(pk=parent.pk)
            clone.pk = uuid.uuid4()
            clone.key = root.get_next_child_key()
            clone.value = 'Cloned'
            with CaptureQueriesContext(connection) as cloned:
                clone.save(force_insert=True)
            self._assert_no_tree_rewrite(cloned.captured_queries)
            self.assertEqual(clone.full_value, f'{root.full_value}/Cloned')

    def test_partial_save_uses_stored_path_fields_omitted_from_update_fields(self) -> None:
        org = Organization.default()
        with tmp_to_org(org):
            root = Node.org_root()
            parent = root.create_child('A')
            child = parent.create_child('Child')
            other = root.create_child('Other')

            parent.value = 'B'
            parent.key = other.get_next_child_key()
            moved_key = parent.key
            parent.save(update_fields=['key'])

            self.assertEqual(parent.value, 'B')
            self.assertEqual(parent.full_value, f'{other.full_value}/A')
            parent.refresh_from_db()
            self.assertEqual(parent.value, 'A')
            self.assertEqual(parent.key, moved_key)
            self.assertEqual(parent.parent_key, other.key)
            self.assertEqual(parent.full_value, f'{other.full_value}/A')
            child.refresh_from_db()
            self.assertEqual(child.full_value, f'{root.full_value}/A/Child')

            node = root.create_child('Keep')
            descendant = node.create_child('Descendant')
            original_key = node.key
            node.value = 'Renamed'
            node.key = other.get_next_child_key()
            unsaved_key = node.key
            node.save(update_fields=['value'])

            self.assertEqual(node.key, unsaved_key)
            self.assertEqual(node.full_value, f'{root.full_value}/Renamed')
            node.refresh_from_db()
            self.assertEqual(node.value, 'Renamed')
            self.assertEqual(node.key, original_key)
            self.assertEqual(node.full_value, f'{root.full_value}/Renamed')
            descendant.refresh_from_db()
            self.assertEqual(descendant.parent_key, original_key)
            self.assertEqual(
                descendant.full_value, f'{root.full_value}/Renamed/Descendant'
            )

            node.value = 'Nope'
            node.key = other.get_next_child_key()
            node.save(False, False, None, ['full_value'])
            node.refresh_from_db()
            self.assertEqual(node.value, 'Renamed')
            self.assertEqual(node.key, original_key)
            self.assertEqual(node.full_value, f'{root.full_value}/Renamed')
            descendant.refresh_from_db()
            self.assertEqual(
                descendant.full_value, f'{root.full_value}/Renamed/Descendant'
            )
