from types import SimpleNamespace

from django.db import connection, transaction
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.permissions import IsAuthenticated
from rest_framework.test import APIRequestFactory, force_authenticate

from audits.api import TicketAuditViewSet
from tickets.api.ticket import TicketViewSet
from tickets.models import Ticket, WorkflowNodeInstance
from tickets.reporting import TicketReportExporter
from tickets.serializers.ticket.ticket import TicketSerializer
from tickets.tests import test_workflow as fixtures
from tickets.workflow.engine import WorkflowEngine
from users.models import User


class CcTicketListTests(TestCase):
    alice: User
    bob: User
    factory: APIRequestFactory
    engine: WorkflowEngine

    setUpTestData = classmethod(fixtures.WorkflowTests.setUpTestData.__func__)
    setUp = fixtures.WorkflowTests.setUp
    create_workflow = fixtures.WorkflowTests.create_workflow
    start = fixtures.WorkflowTests.start
    task = fixtures.WorkflowTests.task

    def list_tickets(self, user, **filters):
        request = self.factory.get('/api/v1/tickets/tickets/', filters)
        force_authenticate(request, user)
        with transaction.atomic():
            return TicketViewSet.as_view(
                {'get': 'list'}, permission_classes=[IsAuthenticated],
            )(request)

    def listed_ids(self, user, **filters):
        response = self.list_tickets(user, **filters)
        self.assertEqual(response.status_code, 200, response.data)
        rows = response.data.get('results', []) if isinstance(response.data, dict) else response.data
        return [str(row['id']) for row in rows]

    def test_ticket_and_audit_pages_share_approval_queries(self) -> None:
        workflow = self.create_workflow(levels=2)
        instances = [self.start(workflow) for _ in range(4)]
        for instance in instances:
            self.engine.approve(self.task(instance, self.bob), self.bob)
        pending = {str(i.ticket.pk): str(self.task(i, self.alice).pk) for i in instances}
        for view in (TicketViewSet, TicketAuditViewSet):
            route = view.as_view({'get': 'list'}, permission_classes=[IsAuthenticated])
            counts = []
            for size in (1, len(instances)):
                request = self.factory.get('/', {'limit': size})
                force_authenticate(request, self.alice)
                with CaptureQueriesContext(connection) as queries:
                    response = route(request)
                self.assertEqual(response.status_code, 200, response.data)
                rows = response.data['results']
                self.assertEqual(len(rows), size)
                for row in rows:
                    self.assertEqual(row['my_tasks'], [pending[str(row['id'])]])
                    self.assertEqual([step['state'] for step in row['process_map']], ['approved', 'pending'])
                    self.assertEqual(row['process_map'][0]['processor'], str(self.bob.pk))
                counts.append(len(queries))
            self.assertLessEqual(counts[1], counts[0], view.__name__)

        self.engine.approve(self.task(instances[0], self.alice), self.alice)
        rows = self.list_tickets(self.alice, limit=4).data['results']
        finished = next(row for row in rows if str(row['id']) == str(instances[0].ticket.pk))
        self.assertEqual(finished['my_tasks'], [])

    def test_report_uses_snapshot_for_skipped_and_legacy_approval_steps(self) -> None:
        workflow = self.create_workflow(levels=2)
        first, second = (self.start(workflow) for _ in range(2))
        for instance in (first, second):
            self.engine.approve(self.task(instance, self.bob), self.bob)
        WorkflowNodeInstance.objects.filter(instance=first, node__type='approval', state='running').update(state='skipped')
        legacy = Ticket.objects.create(title='Legacy', org_id=first.ticket.org_id, approval_step=1)
        queryset = Ticket.objects.filter(pk__in=[first.ticket.pk, second.ticket.pk, legacy.pk])
        report = TicketReportExporter(
            view=SimpleNamespace(get_serializer=TicketSerializer), request=self.factory.get('/'),
            queryset=TicketSerializer.setup_eager_loading(queryset),
        )
        self.addCleanup(report.records.close)
        with CaptureQueriesContext(connection) as queries:
            distribution = report.get_summary_sections()[-1]
        self.assertEqual(distribution['rows'], [['1', 2], ['2', 1]])
        self.assertFalse(any('tickets_workflownodeinstance' in q['sql'] for q in queries))

    def test_cc_filter_excludes_other_relationships_and_keeps_finished_tickets(self):
        copied = Ticket.objects.create(title='Copied request', applicant=self.applicant, org_id=self.org.id)
        copied.cc_users.add(self.carol, self.bob)
        finished = Ticket.objects.create(title='Finished copy', applicant=self.applicant,
                                         org_id=self.org.id, state='approved', status='closed')
        finished.cc_users.add(self.carol)
        own = Ticket.objects.create(title='My own request', applicant=self.carol, org_id=self.org.id)
        own.cc_users.add(self.bob)
        other = Ticket.objects.create(title='Someone else received a copy', applicant=self.applicant,
                                      org_id=self.org.id)
        other.cc_users.add(self.bob)

        self.assertCountEqual(self.listed_ids(self.carol, cc_users__id=str(self.carol.pk)),
                              [str(copied.pk), str(finished.pk)])
        self.assertEqual(self.listed_ids(self.carol, cc_users__id=str(self.carol.pk), state='approved'),
                         [str(finished.pk)])
        self.assertEqual(self.listed_ids(self.outsider, cc_users__id=str(self.carol.pk)), [])
        self.assertEqual(self.list_tickets(self.carol, cc_users__id='not-a-uuid').status_code, 400)

    def test_ticket_appears_only_after_cc_node_runs_and_is_not_an_approval_task(self):
        definition = fixtures.approval_definition([self.alice], levels=2)
        definition['nodes'].insert(2, {'id': 'notify', 'type': 'cc', 'config': {
            'users': [str(self.carol.pk)],
        }})
        definition['edges'] = [['start', 'approval_0'], ['approval_0', 'notify'],
                               ['notify', 'approval_1'], ['approval_1', 'end']]
        instance = self.start(self.create_workflow(definition))
        filters = {'cc_users__id': str(self.carol.pk)}
        self.assertEqual(self.listed_ids(self.carol, **filters), [])

        self.engine.approve(self.task(instance, self.alice), self.alice)
        self.assertEqual(self.listed_ids(self.carol, **filters), [str(instance.ticket_id)])
        self.assertEqual(self.listed_ids(self.carol, assignees__id=str(self.carol.pk), state='pending'), [])
        self.assertEqual(self.listed_ids(self.carol, processed_by=str(self.carol.pk)), [])
        self.assertEqual(self.listed_ids(self.alice, assignees__id=str(self.alice.pk), state='pending'),
                         [str(instance.ticket_id)])

        self.engine.reject(self.task(instance, self.alice), self.alice)
        self.assertEqual(self.listed_ids(self.carol, **filters), [str(instance.ticket_id)])
