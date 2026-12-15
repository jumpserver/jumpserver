from copy import deepcopy
from unittest.mock import patch

from django.template.loader import render_to_string
from django.test import SimpleTestCase

from common.sdk.im.slack import Slack, SlackRenderer, URL
from common.utils.common import convert_html_to_markdown


class SlackMarkdownTests(SimpleTestCase):
    def setUp(self) -> None:
        self.slack = Slack()

    def test_links_keep_the_destination_and_label(self) -> None:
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
                self.assertEqual(self.slack.markdown(markdown), expected)

    def test_links_use_mistunes_url_safety_checks(self) -> None:
        for url in ('javascript:alert', 'javascript%3Aalert', 'data:text/html,unsafe'):
            with self.subTest(url=url):
                self.assertEqual(self.slack.markdown(f'[Open]({url})'), '<#harmful-link|Open>\n')

    def test_link_query_parameters_are_escaped(self) -> None:
        self.assertEqual(
            self.slack.markdown('[Open](https://example.com/?a=1&b=2)'),
            '<https://example.com/?a=1&amp;b=2|Open>\n',
        )

    def test_fenced_code_accepts_language_info(self) -> None:
        for info in ('', 'python'):
            with self.subTest(info=info):
                self.assertEqual(self.slack.markdown(f'```{info}\nprint(1)\n```'), '```\nprint(1)\n```')

    def test_headings_accept_renderer_attributes(self) -> None:
        self.assertEqual(SlackRenderer().heading('Alert', level=2, id='alert'), '*Alert*\n')

    def test_existing_message_formatting_is_preserved(self) -> None:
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
                self.assertEqual(self.slack.markdown(markdown), expected)

    def test_convert_to_blocks_preserves_dividers_and_skips_blank_lines(self) -> None:
        self.assertEqual(self.slack.convert_to_markdown('# Alert\n\n---\n[Open](https://example.com)'), {
            'blocks': [
                {'type': 'section', 'text': {'type': 'mrkdwn', 'text': '*Alert*\n'}},
                {'type': 'divider'},
                {'type': 'section', 'text': {'type': 'mrkdwn', 'text': '<https://example.com|Open>\n'}},
            ],
        })

    def test_command_alert_sends_one_code_block(self) -> None:
        html = render_to_string('terminal/_msg_command_alert.html', {
            'command': 'echo slack-reject-test', 'items': {'Asset': 'demo'},
            'session_url': 'https://example.com/session',
        })
        with patch.object(self.slack._client, 'request') as post:
            self.slack.send_text(['U1'], convert_html_to_markdown(html))
        blocks = post.call_args.kwargs['json']['blocks']
        self.assertEqual(len(blocks), 4)
        self.assertIn('<https://example.com/session|', blocks[1]['text']['text'])
        self.assertEqual(blocks[-1], {
            'type': 'section', 'text': {'type': 'mrkdwn', 'text': '```\necho slack-reject-test\n```'}
        })

    def test_multiline_code_keeps_whitespace_and_surrounding_fields(self) -> None:
        body = '**A:** one\n**B:** two\n---\n```sh\n  cat a\n\n  echo a && echo b > out\n```\nAfter'
        blocks = self.slack.convert_to_markdown(body)['blocks']
        self.assertEqual(blocks[2], {'type': 'divider'})
        self.assertEqual([b['text']['text'] for b in blocks if b['type'] == 'section'], [
            '*A:* one\n', '*B:* two\n', '```\n  cat a\n\n  echo a &amp;&amp; echo b &gt; out\n```', 'After\n',
        ])

    def test_code_that_cannot_fit_in_a_fenced_section_stays_literal(self) -> None:
        for code in ('echo ```', 'a' * 1500 + '\n' + 'b' * 1500):
            with self.subTest(length=len(code)):
                blocks = self.slack.convert_to_markdown(f'~~~\n{code}\n~~~')['blocks']
                self.assertEqual(blocks, [{
                    'type': 'rich_text', 'elements': [{
                        'type': 'rich_text_preformatted', 'elements': [{'type': 'text', 'text': code}],
                    }],
                }])

    def test_send_text_delivers_link_notifications_to_each_recipient(self) -> None:
        delivered = []

        def record_request(*args, **kwargs):
            delivered.append((args, deepcopy(kwargs)))

        with patch.object(self.slack._client, 'request', side_effect=record_request):
            self.slack.send_text(['U1', 'U2'], '[Open ticket](https://example.com/tickets/1)')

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
