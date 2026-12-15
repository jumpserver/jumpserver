from datetime import datetime, timezone
from types import SimpleNamespace

from django.test import SimpleTestCase
from django.utils.timezone import override

from common.utils import convert_html_to_markdown
from .rendering import notification_time
from .serializers.site_msgs import MessageContentSerializer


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
