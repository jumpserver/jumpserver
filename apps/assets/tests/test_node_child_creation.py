from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APITestCase

from assets.models import Node
from orgs.models import Organization
from orgs.utils import tmp_to_org


class NodeChildCreationTests(APITestCase):
    def test_sibling_creation_keeps_paths_and_does_not_rewrite_the_tree(self) -> None:
        org = Organization.default()
        with tmp_to_org(org):
            root = Node.org_root()
            parent = root.create_child('Parent')
            child = parent.create_child('Child')
            self.assertEqual(child.full_value, f'{root.full_value}/Parent/Child')

            with CaptureQueriesContext(connection) as early:
                parent.create_child('Early')
            with CaptureQueriesContext(connection) as later:
                for index in range(20):
                    parent.create_child(f'Later {index}')

            self.assertGreater(len(early), 0)
            self.assertLessEqual(len(later), len(early) * 20)
            self.assertFalse(any(
                ' LIKE ' in query['sql'] for query in later.captured_queries
            ))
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
            untouched = parent.get_children().get(value='Later 0')
            self.assertEqual(untouched.full_value, f'{parent.full_value}/Later 0')

            other = root.create_child('Other')
            child.parent = other
            child.refresh_from_db()
            self.assertEqual(child.parent_key, other.key)
            self.assertEqual(child.full_value, f'{other.full_value}/Child')
