from copy import deepcopy
from unittest.mock import patch

from django.test import SimpleTestCase

from common.sdk.im.slack import Slack, SlackRenderer, URL


class SlackMarkdownTests(SimpleTestCase):
    def setUp(self):
        self.client = Slack()

    def test_links_keep_the_destination_and_label(self):
        cases = (
            ('[Open ticket](https://example.com/tickets/1)',
             '<https://example.com/tickets/1|Open ticket>\n'),
            ('[Open ticket](https://example.com/tickets/1 "Ticket title")',
             '<https://example.com/tickets/1|Ticket title>\n'),
            ('<https://example.com/tickets/1>',
             '<https://example.com/tickets/1|https://example.com/tickets/1>\n'),
            ('[Email](mailto:admin@example.com)', '<mailto:admin@example.com|Email>\n'),
            ('[](https://example.com)', '<https://example.com>\n'),
        )
        for markdown, expected in cases:
            with self.subTest(markdown=markdown):
                self.assertEqual(self.client.markdown(markdown), expected)

    def test_links_use_mistunes_url_safety_checks(self):
        for url in ('javascript:alert', 'javascript%3Aalert', 'data:text/html,unsafe'):
            with self.subTest(url=url):
                self.assertEqual(self.client.markdown(f'[Open]({url})'), '<#harmful-link|Open>\n')

    def test_link_query_parameters_are_escaped(self):
        self.assertEqual(
            self.client.markdown('[Open](https://example.com/?a=1&b=2)'),
            '<https://example.com/?a=1&amp;b=2|Open>\n',
        )

    def test_fenced_code_accepts_language_info(self):
        for info in ('', 'python'):
            with self.subTest(info=info):
                self.assertEqual(self.client.markdown(f'```{info}\nprint(1)\n```'), '`print(1)\n`')

    def test_headings_accept_renderer_attributes(self):
        self.assertEqual(SlackRenderer().heading('Alert', level=2, id='alert'), '*Alert*\n')

    def test_existing_message_formatting_is_preserved(self):
        cases = (
            ('plain text', 'plain text\n'),
            ('# Alert', '*Alert*\n'),
            ('**Important**', '*Important*\n'),
            ('- first\n- second', '• first\n• second\n'),
            ('1. first\n2. second', '• first\n• second\n'),
            ('A & B', 'A &amp; B\n'),
        )
        for markdown, expected in cases:
            with self.subTest(markdown=markdown):
                self.assertEqual(self.client.markdown(markdown), expected)

    def test_convert_to_blocks_preserves_dividers_and_skips_blank_lines(self):
        self.assertEqual(self.client.convert_to_markdown('# Alert\n\n---\n[Open](https://example.com)'), {
            'blocks': [
                {'type': 'section', 'text': {'type': 'mrkdwn', 'text': '*Alert*\n'}},
                {'type': 'divider'},
                {'type': 'section', 'text': {'type': 'mrkdwn', 'text': '<https://example.com|Open>\n'}},
            ],
        })

    def test_notification_with_code_fence_can_be_converted_to_blocks(self):
        blocks = self.client.convert_to_markdown('```python\nprint(1)\n```')['blocks']
        self.assertTrue(blocks)
        self.assertTrue(all(block['type'] == 'section' for block in blocks))

    def test_send_text_delivers_link_notifications_to_each_recipient(self):
        delivered = []

        def record_request(*args, **kwargs):
            delivered.append((args, deepcopy(kwargs)))

        with patch.object(self.client._client, 'request', side_effect=record_request):
            self.client.send_text(['U1', 'U2'], '[Open ticket](https://example.com/tickets/1)')

        self.assertEqual(len(delivered), 2)
        for (args, kwargs), channel in zip(delivered, ['U1', 'U2']):
            self.assertEqual(args, ('post', URL.SEND_MESSAGE))
            self.assertEqual(kwargs['json'], {
                'channel': channel,
                'blocks': [{
                    'type': 'section',
                    'text': {'type': 'mrkdwn', 'text': '<https://example.com/tickets/1|Open ticket>\n'},
                }],
            })
