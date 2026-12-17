from unittest.mock import patch

from django.db.utils import load_backend
from django.test import SimpleTestCase

from assets.models import Asset, Node
from common.db.fields import RelatedManager
from orgs.api import OrgViewSet
from orgs.models import Organization


class MySQL57RegexTests(SimpleTestCase):
    def test_oceanbase_node_and_attribute_queries_avoid_regexp_binary(self) -> None:
        backend = load_backend('jumpserver.db.backends.mysql57')
        connection = backend.DatabaseWrapper({'NAME': 'jumpserver'})
        connection.mysql_server_data = {'version': '5.7.25-OceanBase-v4.1.0.0'}

        first, second = Node(key='1:1'), Node(key='1:2')
        with patch.object(Node.objects, 'filter', return_value=[first, second]):
            condition = Asset.get_json_filter_attr_q('nodes', [first.pk, second.pk], 'm2m_all')
        rules = {'type': 'attrs', 'attrs': [{'name': 'name', 'match': 'regex', 'value': '^Prod'}]}
        queries = {
            'attribute rule': RelatedManager.filter_queryset(rules, Asset.objects.all()),
            'descendants': Node.get_nodes_all_children([first]),
            'roots': Node.org_root_nodes(),
            'siblings': first.get_siblings(),
            'org deletion': OrgViewSet().get_data_from_model(Organization.root(), Node),
            'm2m_all': Asset.objects.filter(condition),
        }
        for name, queryset in queries.items():
            with self.subTest(query=name):
                sql, _ = queryset.query.get_compiler(connection=connection).as_sql()
                self.assertNotIn('REGEXP BINARY', sql)
                self.assertEqual(sql.count(' REGEXP '), 2 if name == 'm2m_all' else 1)
