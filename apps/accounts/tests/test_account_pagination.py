from uuid import UUID

from django.test import TestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.api.account.account import AccountViewSet
from accounts.models import Account
from assets.models import Asset, Platform
from orgs.models import Organization
from orgs.utils import tmp_to_org
from rbac.builtin import BuiltinRole
from users.models import User


class AccountPaginationTests(TestCase):
    def test_equal_values_keep_id_order_across_pages(self):
        org = Organization.default()
        self.enterContext(tmp_to_org(org))
        user = User.objects.create(username='account-page-admin')
        org.add_member(user, role=BuiltinRole.org_admin)
        platform = Platform.objects.create(name='Page test', category='host', type='linux')
        # Insert the two matching accounts in reverse ID order on different assets.
        for pk, name, username in [
            (1, 'admin', 'test'), (3, 'root', 'root'), (2, 'root', 'root'), (4, 'test', 'admin'),
        ]:
            asset = Asset.objects.create(name=f'host-{pk}', address=f'192.0.2.{pk}', platform=platform)
            Account.objects.create(id=UUID(int=pk), name=name, username=username, asset=asset)

        factory = APIRequestFactory()
        view = AccountViewSet.as_view({'get': 'list'})
        for order, expected in [
            (None, [1, 2, 3, 4]),
            ('name', [1, 2, 3, 4]),
            ('-name', [4, 2, 3, 1]),
            ('username', [4, 2, 3, 1]),
            ('-username', [1, 2, 3, 4]),
        ]:
            with self.subTest(order=order):
                params = {'limit': 2, 'fields': 'id'}
                if order:
                    params['order'] = order
                ids = []
                for offset in (0, 2):
                    request = factory.get('/api/v1/accounts/accounts/', {**params, 'offset': offset})
                    force_authenticate(request, user=user)
                    response = view(request)
                    self.assertEqual(response.status_code, 200)
                    ids.extend(row['id'] for row in response.data['results'])
                self.assertEqual(ids, [str(UUID(int=pk)) for pk in expected])
