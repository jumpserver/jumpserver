import json
import os
import sys
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import UUID

import yaml
from ansible.config.manager import ConfigManager
from ansible.executor.play_iterator import PlayIterator
from ansible.inventory.host import Host
from ansible.plugins.strategy.free import StrategyModule as FreeStrategy
from django.test import SimpleTestCase, override_settings

from accounts.automations.base.manager import BaseChangeSecretPushManager
from accounts.automations.change_secret.manager import ChangeSecretManager
from accounts.automations.methods import BASE_DIR
from accounts.automations.push_account.manager import PushAccountManager
from assets.automations.methods import get_platform_automation_methods
from libs.ansible.strategy_plugins.jms_ad_per_controller import StrategyModule
from ops.ansible.callback import DefaultCallback
from ops.ansible.docker import prepare_isolated_ansible_runtime
from ops.ansible.runner import SuperPlaybookRunner


class ADAccountSchedulingTests(SimpleTestCase):
    managers = (ChangeSecretManager, PushAccountManager)

    def generate(self, manager: type[BaseChangeSecretPushManager], target: str, root: Path) -> Path:
        method, = get_platform_automation_methods(Path(BASE_DIR) / manager.method_type() / target)
        path = manager.generate_playbook(method, root / 'batch')
        if not path:
            self.fail('Missing account playbook')
        playbook = Path(path)
        self.assertFalse((playbook.parent / 'strategy_plugins').exists())
        return playbook

    def test_local_windows_keeps_the_default_strategy(self) -> None:
        for manager in self.managers:
            with self.subTest(action=manager.method_type()), TemporaryDirectory() as directory:
                playbook = self.generate(manager, 'host/windows', Path(directory))
                play, = yaml.safe_load(playbook.read_text())
                self.assertNotIn('strategy', play)

    @override_settings(ANSIBLE_DOCKER_ENABLED=True)
    def test_ssh_executor_finds_the_strategy_after_relocation(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source = root / 'core'
            source.mkdir()
            env = prepare_isolated_ansible_runtime(str(source))
            worker = source.rename(root / 'worker')
            config = worker / Path(env['ANSIBLE_CONFIG']).relative_to(source)
            paths = ConfigManager(conf_file=str(config)).get_config_value('DEFAULT_STRATEGY_PLUGIN_PATH')
            self.assertTrue(any(
                path.is_relative_to(worker) and (path / 'jms_ad_per_controller.py').is_file()
                for path in map(Path, paths)
            ))

    def test_a_busy_or_unreachable_controller_does_not_block_another_queue(self) -> None:
        hosts = []
        for name in ('a1', 'a2', 'b1', 'b2', 'b3'):
            host = Host(name)
            host.vars['jms_asset'] = {'id': name[0], 'address': 'shared-gateway'}
            hosts.append(host)
        self.enterContext(patch.object(FreeStrategy, 'get_hosts_left', return_value=hosts))
        strategy = object.__new__(StrategyModule)
        strategy._tqm = Mock(_unreachable_hosts={})
        strategy._blocked_hosts = {}
        iterator = Mock(spec=PlayIterator)
        done = set()

        def next_task(host: Host, *, peek: bool) -> tuple[None, object | None]:
            self.assertTrue(peek)
            return None, None if host.name in done else object()

        def active() -> list[str | None]:
            return [host.name for host in strategy.get_hosts_left(iterator)]

        iterator.get_next_task_for_host.side_effect = next_task
        self.assertEqual(active(), ['a1', 'b1'])
        # The iterator has no more tasks for a1, but its verification is still running.
        done.update(('a1', 'b1'))
        strategy._blocked_hosts['a1'] = True
        self.assertEqual(active(), ['a1', 'b2'])
        strategy._tqm._unreachable_hosts['b2'] = True
        self.assertEqual(active(), ['a1', 'b3'])
        strategy._blocked_hosts.clear()
        self.assertEqual(active(), ['a2', 'b3'])

    @override_settings(ANSIBLE_DOCKER_ENABLED=False)
    def test_ansible_runs_controllers_in_parallel_and_continues_after_failure(self) -> None:
        for manager, target in product(self.managers, ('host/windows_ad', 'custom/ldap')):
            with self.subTest(action=manager.method_type(), target=target), TemporaryDirectory() as directory:
                root = Path(directory)
                playbook = self.generate(manager, target, root)
                play, = yaml.safe_load(playbook.read_text())
                # Exercise the generated strategy with local actions only, without AD credentials.
                play['tasks'] = [
                    {'name': 'Change', 'ansible.builtin.debug': {'msg': 'update'}},
                    {'name': 'Verify', 'ansible.builtin.assert': {'that': "inventory_hostname != 'a1'"}},
                ]
                playbook.write_text(yaml.safe_dump([play]))
                hosts = {
                    name: {'ansible_connection': 'local', 'jms_asset': {'id': name[0]}}
                    for name in ('a1', 'a2', 'b1', 'b2')
                }
                inventory = root / 'hosts.json'
                inventory.write_text(json.dumps({'all': {'hosts': hosts}}))
                callback = DefaultCallback()
                runner = SuperPlaybookRunner(str(inventory), str(playbook), str(root), callback=callback)
                with (
                    patch.dict(os.environ, PATH=f'{Path(sys.executable).parent}{os.pathsep}{os.environ["PATH"]}'),
                    patch.object(callback, 'event_handler', wraps=callback.event_handler) as handler,
                ):
                    runner.run(forks=4, quiet=True, timeout=30)
                self.assertTrue(callback.finished, callback.status)
                self.assertEqual(set(callback.summary['failures']), {'a1'})
                self.assertCountEqual(callback.summary['ok'], ['a2', 'b1', 'b2'])
                events = []
                task_ids = []
                for call in handler.call_args_list:
                    data = call.args[0]
                    event = data['event']
                    if event == 'playbook_on_task_start':
                        # The SSH executor parses each event ID as a UUID.
                        task_ids.append(UUID(data['uuid']))
                    if event in ('runner_on_start', 'runner_on_ok', 'runner_on_failed'):
                        events.append((event, data['event_data']['host'], data['event_data']['task']))
                self.assertEqual(len(set(task_ids)), len(hosts) * len(play['tasks']))
                self.assertCountEqual(events[:2], [
                    ('runner_on_start', 'a1', 'Change'), ('runner_on_start', 'b1', 'Change'),
                ])
                for first, second, result in [('a1', 'a2', 'runner_on_failed'), ('b1', 'b2', 'runner_on_ok')]:
                    self.assertLess(events.index((result, first, 'Verify')),
                                    events.index(('runner_on_start', second, 'Change')))
