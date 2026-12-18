import sys
from unittest.mock import patch

from django.test import SimpleTestCase

from terminal.models import Status, Terminal
from terminal.runtime_stats import StatSerializer
from terminal.startup import BaseTerminal


class RuntimeStatsTests(SimpleTestCase):
    def setUp(self) -> None:
        with patch.object(BaseTerminal, 'get_remote_addr', return_value='127.0.0.1'):
            self.component = BaseTerminal('Celery', 'celery')

    def test_existing_terminal_reports_without_registration_dependencies(self) -> None:
        terminal = Terminal(name=self.component.name, type=self.component.type)
        with (
            patch.dict(sys.modules, {'terminal.serializers': None, 'terminal.serializers.terminal': None}),
            patch.object(Terminal.objects, 'filter') as lookup,
            patch.object(terminal, 'save'),
            patch.object(Status, 'save', autospec=True) as save,
            patch('terminal.startup.get_memory_usage', return_value=42.5),
        ):
            lookup.return_value.first.return_value = terminal
            self.component.send_runtime_heartbeat()

        save.assert_called_once()
        stat = save.call_args.args[0]
        self.assertIs(stat.terminal, terminal)
        self.assertEqual(stat.memory_used, 42.5)

    def test_missing_terminal_uses_registration_serializer(self) -> None:
        with (
            patch.object(Terminal.objects, 'filter') as lookup,
            patch('terminal.serializers.terminal.TerminalRegistrationSerializer') as registration,
        ):
            lookup.return_value.first.return_value = None
            terminal = self.component.get_or_register_terminal()

        registration.assert_called_once_with(data={
            'name': self.component.name, 'type': 'celery', 'remote_addr': '127.0.0.1',
        })
        registration.return_value.is_valid.assert_called_once()
        self.assertIs(terminal, registration.return_value.save.return_value)

    def test_api_and_websocket_share_the_heartbeat_serializer(self) -> None:
        from terminal.serializers import StatSerializer as ApiStatSerializer
        from terminal.serializers.terminal import StatSerializer as TerminalStatSerializer

        self.assertIs(ApiStatSerializer, StatSerializer)
        self.assertIs(TerminalStatSerializer, StatSerializer)
