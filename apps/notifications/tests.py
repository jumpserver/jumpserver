from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from django.test import SimpleTestCase, TestCase
from django.utils.timezone import override

from common.utils import convert_html_to_markdown
from users.models import User
from .models import MessageContent, SiteMessage
from .rendering import notification_time
from .serializers.site_msgs import MessageContentSerializer, SiteMessageSerializer
from .site_msg import SiteMessageUtil
from .ws import SiteMsgWebsocket


class SiteMessageRenderingTests(SimpleTestCase):
    def test_markdown_accepts_encoded_html_and_converter_options(self) -> None:
        html = '<meta charset="utf-8"><h1>工单</h1>'.encode()
        self.assertEqual(convert_html_to_markdown(html, heading_style='ATX'), '# 工单')

    def test_local_time_and_native_markdown(self) -> None:
        render = MessageContentSerializer.get_message
        markdown = '**Ticket** [link](https://example.org)'
        self.assertEqual(render(SimpleNamespace(message=markdown)), markdown)
        timestamp = notification_time(datetime(2026, 1, 1, 18, 30, tzinfo=timezone.utc))
        with override('Asia/Shanghai'):
            self.assertEqual(render(SimpleNamespace(message=timestamp)), '2026-01-02 02:30:00')
            fallback = '<time data-jms-local datetime="invalid">fallback</time>'
            self.assertEqual(render(SimpleNamespace(message=fallback)), 'fallback')

    def test_legacy_ticket_fields_are_rendered_as_list_items(self) -> None:
        ticket = (
            '<div class="ticket-container"><div class="card"><p class="field-group">'
            '<span class="field-name"><strong>Title</strong></span>'
            '<span class="field-value">Example</span></p></div></div>'
        )
        rendered = MessageContentSerializer.get_message(SimpleNamespace(message=ticket))
        self.assertIn('* **Title** Example', rendered)


class SiteMessageSenderTests(TestCase):
    def setUp(self) -> None:
        self.recipient, self.sender = User.objects.bulk_create([
            User(username='site-recipient', name='Recipient'),
            User(username='site-sender', name='Sender'),
        ])
        self.socket = SiteMsgWebsocket()
        self.socket._user_id = self.recipient.pk

    def test_snapshot_and_api_list_batch_senders_and_preserve_recipient_scope(self) -> None:
        contents = MessageContent.objects.bulk_create([
            MessageContent(subject=str(i), message=f'Body {i}', display_mode='popup', sender=self.sender)
            for i in range(6)
        ])
        SiteMessage.objects.bulk_create([
            SiteMessage(user=self.recipient, content=content, has_read=(i == 4))
            for i, content in enumerate(contents[:5])
        ] + [SiteMessage(user=self.sender, content=contents[5])])
        with self.assertNumQueries(4) as queries:
            count, messages = self.socket._snapshot(initial=False)
        self.assertNotIn('password', queries[-1]['sql'].lower())
        self.assertEqual(count, 4)
        self.assertCountEqual(
            [(msg['content']['message'], msg['content']['sender']) for msg in messages],
            [(f'Body {i}', str(self.sender)) for i in range(4)],
        )
        with self.assertNumQueries(3):
            page = SiteMessageUtil.get_user_all_msgs(str(self.recipient.pk))
            data = SiteMessageSerializer(page, many=True).data
        self.assertCountEqual(
            [(msg['content']['subject'], msg['content']['sender']) for msg in data],
            [(str(i), str(self.sender)) for i in range(5)],
        )

    def test_snapshot_handles_system_messages_and_deleted_senders(self) -> None:
        for sender_id in (None, uuid4()):
            content = MessageContent.objects.create(
                subject='Notice', message='Body', display_mode='popup', sender_id=sender_id,
            )
            SiteMessage.objects.create(user=self.recipient, content=content)
        count, messages = self.socket._snapshot(initial=False)
        self.assertEqual(count, 2)
        self.assertEqual([msg['content']['sender'] for msg in messages], ['', ''])
