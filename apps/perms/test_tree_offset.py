from unittest.mock import Mock

from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from perms.api.user_permission.tree.node_with_asset import UserPermedNodesWithAssetsAsTreeApi


class TreeOffsetTests(SimpleTestCase):
    def test_non_numeric_offset_is_a_validation_error(self) -> None:
        view = UserPermedNodesWithAssetsAsTreeApi()
        for offset in ('abc', '', '1.5'):
            with self.subTest(offset=offset), self.assertRaises(ValidationError) as context:
                view.list(Mock(query_params={'offset': offset}))
            self.assertIn('offset', context.exception.detail)
