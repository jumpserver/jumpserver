from uuid import uuid4

from django.db import connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.permissions import IsAuthenticated
from rest_framework.test import APIRequestFactory, force_authenticate

from assets.models import Asset, Platform
from audits.api import TicketAuditViewSet
from orgs.models import Organization
from orgs.utils import tmp_to_org, tmp_to_root_org
from tickets.api.ticket import TicketViewSet
from tickets.filters import ASSET_SEARCH_BATCH_SIZE, ASSET_SEARCH_INLINE_LIMIT, TicketFilter
from tickets.models import Ticket
from users.models import User


class TicketAssetSearchTests(TestCase):
    def setUp(self) -> None:
        self.org = Organization.default()
        self.enterContext(tmp_to_org(self.org))
        self.user = User.objects.create(username='ticket-search')
        self.platform = Platform.objects.create(name='Ticket search', category='host', type='linux')
        self.first, self.second = Asset.objects.bulk_create([
            Asset(name='web-node', address='web.example.test', platform=self.platform),
            Asset(name='database-node', address='db.example.test', platform=self.platform),
        ])

    def add_assets(self, count: int) -> list[Asset]:
        return Asset.objects.bulk_create([
            Asset(name=f'web-{i}', address=f'host-{i}.example.test', platform=self.platform)
            for i in range(count)
        ], batch_size=100)

    def search(self, value: str) -> list[Ticket]:
        visible = Ticket.get_viewable_tickets(self.user, can_audit=False)
        return list(TicketFilter.filter_relevant_asset(visible, 'relevant_asset', value))

    def test_inline_and_broad_search_preserve_legacy_data_and_visibility(self) -> None:
        with tmp_to_root_org():
            other = Asset.objects.create(name='web-remote', address='outside.example.test',
                                         platform=self.platform, org_id=str(uuid4()))
        first_id = str(self.first.pk)
        common = {'applicant': self.user, 'org_id': self.org.id}
        nested, key, snapshot, text, remote, hidden = Ticket.objects.bulk_create([
            Ticket(**common, title='nested', request_data={'resources': [{'text': f'asset={first_id.upper()}!'}]}),
            Ticket(**common, title='key', request_data={'plugin': {first_id.upper(): 'match'}}),
            Ticket(**common, title='snapshot', rel_snapshot={'deleted': 'web-historical'}),
            Ticket(**common, title='legacy', request_data={'apply_run_asset': 'web-legacy'}),
            Ticket(title='remote', applicant=self.user, org_id=other.org_id, request_data={'item': str(other.pk)}),
            Ticket(title='hidden', org_id=self.org.id, request_data={'item': first_id}),
        ])
        for extra in (0, ASSET_SEARCH_INLINE_LIMIT):
            if extra:
                self.add_assets(extra)
            with self.subTest(extra=extra):
                self.assertCountEqual(self.search('web-'), [nested, key, snapshot, text, remote])
                self.assertNotIn(hidden, self.search('web-node'))
        self.assertCountEqual(self.search('web.example'), [nested, key])
        self.first.delete()
        self.assertEqual(self.search('web.example'), [])
        self.assertCountEqual(self.search('web-'), [snapshot, text, remote])
        self.assertEqual(self.search('historical'), [snapshot])
        self.assertEqual(self.search('legacy'), [text])

    def test_inline_cutoff_and_no_live_asset_skip_scanning_tickets(self) -> None:
        self.add_assets(ASSET_SEARCH_INLINE_LIMIT - 1)
        ticket = Ticket.objects.create(title='test', org_id=self.org.id, request_data={'asset': str(self.first.pk)})
        for term, expected in (('web-', [ticket]), ('no-match', [])):
            with self.subTest(term=term), self.assertNumQueries(2):
                result = TicketFilter.filter_relevant_asset(Ticket.objects.all(), 'relevant_asset', term)
                self.assertEqual(list(result), expected)
        self.second.name = 'web-another'
        self.second.save(update_fields=['name'])
        with self.assertNumQueries(3):
            result = TicketFilter.filter_relevant_asset(Ticket.objects.all(), 'relevant_asset', 'web-')
            self.assertEqual(list(result), [ticket])

    def test_broad_search_uses_one_projection_for_a_thousand_assets(self) -> None:
        assets = self.add_assets(1000)
        ticket = Ticket.objects.create(title='multi', org_id=self.org.id, request_data={
            'ids': [str(assets[0].pk), str(assets[-1].pk), str(assets[0].pk)],
        })
        with CaptureQueriesContext(connection) as queries:
            result = TicketFilter.filter_relevant_asset(Ticket.objects.all(), 'relevant_asset', 'host-')
            self.assertEqual(list(result), [ticket])
        self.assertEqual(len(queries), 3)
        self.assertIn('request_data', queries[1]['sql'])
        self.assertNotIn('rel_snapshot', queries[1]['sql'])
        self.assertNotIn('ORDER BY', queries[1]['sql'].upper())
        self.assertNotIn(str(assets[0].pk), queries[-1]['sql'])
        self.assertLessEqual(queries[-1]['sql'].upper().count(' OR '), 3)

    def test_broad_search_across_batches_honors_filters_and_order(self) -> None:
        self.add_assets(ASSET_SEARCH_INLINE_LIMIT)
        tickets = Ticket.objects.bulk_create([
            Ticket(title=f'batch-{i:04d}', applicant=self.user, org_id=self.org.id,
                   request_data={'items': [str(self.first.pk)]})
            for i in range(ASSET_SEARCH_BATCH_SIZE + 1)
        ])
        Ticket.objects.create(title='excluded', org_id=self.org.id, request_data=tickets[0].request_data)
        scoped = Ticket.objects.filter(title__startswith='batch-').order_by('-title')
        result = TicketFilter.filter_relevant_asset(scoped, 'relevant_asset', 'web-')
        self.assertEqual(list(result.values_list('pk', flat=True)), [t.pk for t in reversed(tickets)])
        self.assertEqual(list(result[:2]), tickets[-1:-3:-1])

    def test_broad_search_reads_current_request_data_after_edits_and_rollback(self) -> None:
        self.add_assets(ASSET_SEARCH_INLINE_LIMIT)
        ticket = Ticket.objects.create(title='edit', org_id=self.org.id, applicant=self.user,
                                       request_data={'asset': str(self.first.pk)})
        with transaction.atomic():
            Ticket.objects.filter(pk=ticket.pk).update(request_data={'asset': str(self.second.pk)})
            self.assertEqual(self.search('web-'), [])
            transaction.set_rollback(True)
        self.assertEqual(self.search('web-'), [ticket])
        ticket.request_data = {}
        Ticket.objects.bulk_update([ticket], ['request_data'])
        self.assertEqual(self.search('web-'), [])

    def test_list_and_audit_keep_their_own_scope_before_pagination(self) -> None:
        self.add_assets(ASSET_SEARCH_INLINE_LIMIT)
        data = {'asset': str(self.first.pk)}
        common = {'applicant': self.user, 'org_id': self.org.id}
        Ticket.objects.bulk_create([
            Ticket(**common, title='a', request_data=data),
            Ticket(**common, title='b', request_data={'apply_run_asset': 'web-legacy'}),
            Ticket(**common, title='c', rel_snapshot={'name': 'web-history'}),
            Ticket(title='d', org_id=self.org.id, request_data=data),
            Ticket(title='e', org_id=str(uuid4()), applicant=self.user, request_data=data),
            Ticket(**common, title='f', request_data={'asset': str(self.second.pk)}),
        ])
        for view, expected in ((TicketViewSet, ['c', 'e']), (TicketAuditViewSet, ['c', 'd'])):
            with self.subTest(view=view.__name__):
                route = view.as_view({'get': 'list'}, permission_classes=[IsAuthenticated])
                request = APIRequestFactory().get('/', {
                    'relevant_asset': 'web-', 'limit': 2, 'offset': 2, 'order': 'title',
                })
                force_authenticate(request, self.user)
                response = route(request)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(response.data['count'], 4)
                self.assertEqual([row['title'] for row in response.data['results']], expected)
