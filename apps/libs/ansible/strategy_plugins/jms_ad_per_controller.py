"""Serialize account pushes and password changes per AD controller within a play."""

from collections import defaultdict, deque

from ansible.executor.play_iterator import PlayIterator
from ansible.inventory.host import Host
from ansible.playbook.play_context import PlayContext
from ansible.plugins.strategy.free import StrategyModule as FreeStrategy
from ansible.utils.vars import get_unique_id


class StrategyModule(FreeStrategy):
    # Each inventory host represents an account. Keep Ansible's per-host
    # results, but let each controller advance independently through its queue.
    _queues: dict[str, deque[Host]] | None = None

    def run(self, iterator: PlayIterator, play_context: PlayContext) -> int:
        # Free dispatches a task-start event per host. Shared task IDs make
        # ansible-runner append "_2", "_3", ... which the SSH executor rejects.
        for state in iterator.host_states.values():
            state._blocks = [block.copy() for block in state._blocks]
            for block in state._blocks:
                for task in block.get_tasks():
                    task._uuid = get_unique_id()
        return super().run(iterator, play_context)

    def _account_finished(self, iterator: PlayIterator, host: Host) -> bool:
        if host.name in self._tqm._unreachable_hosts:
            return True
        # Ansible advances the iterator before dispatch. Even when no task
        # remains, the last one may still be in flight.
        if self._blocked_hosts.get(host.name):
            return False
        _, task = iterator.get_next_task_for_host(host, peek=True)
        return task is None

    def get_hosts_left(self, iterator: PlayIterator) -> list[Host]:
        if self._queues is None:
            self._queues = defaultdict(deque)
            for host in super().get_hosts_left(iterator):
                # A gateway can replace the connection address for multiple controllers.
                self._queues[host.vars['jms_asset']['id']].append(host)

        active = []
        for queue in self._queues.values():
            while queue and self._account_finished(iterator, queue[0]):
                queue.popleft()
            if queue:
                active.append(queue[0])

        # Let the free strategy distinguish normal completion from all hosts unreachable.
        return active or super().get_hosts_left(iterator)
