"""Per-host results of an Ansible run, collected from the callback's runner events.

The full output stays in the task log; this keeps a bounded summary per host (counts,
timing and the outcome of each task) so executions can be shown and retried per host.
Free of Django imports so it can be unit tested on its own.
"""
import time
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

# Task records kept per host; failures past the limit are still kept, up to the overflow.
MAX_TASKS_PER_HOST = 200
MAX_FAILURE_OVERFLOW = 20
# Characters kept of each output field of a task, and of a host's error summary.
MAX_TEXT = 4096
MAX_ERROR = 2048
TRUNCATED_MARK = '\n… (truncated, see the full log)'

STAT_KEYS = ('ok', 'changed', 'failures', 'dark', 'skipped', 'rescued', 'ignored')
# Host statuses, most severe first.
HOST_STATUSES = ('unreachable', 'failed', 'timeout', 'changed', 'ok', 'skipped')
FAILED_TASK_STATUSES = ('failed', 'unreachable')


def truncate(value: Any, limit: int = MAX_TEXT) -> str:
    if value is None:
        return ''
    if not isinstance(value, str):
        value = str(value)
    if len(value) <= limit:
        return value
    return value[:limit] + TRUNCATED_MARK


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def task_record(status: str, event_data: dict, res: dict) -> dict:
    res = res if isinstance(res, dict) else {}
    if status == 'ok' and res.get('changed'):
        status = 'changed'
    record = {
        'task': truncate(event_data.get('task', ''), 255),
        'action': truncate(event_data.get('task_action', ''), 128),
        'status': status,
        'rc': res.get('rc'),
        'start': event_data.get('start') or '',
        'end': event_data.get('end') or '',
        'duration': event_data.get('duration'),
    }
    if res.get('_ansible_no_log'):
        # The task asked Ansible to hide its output; keep only its outcome.
        record.update({'msg': '', 'stdout': '', 'stderr': '', 'no_log': True})
        return record
    record.update({
        'msg': truncate(res.get('msg', '')),
        'stdout': truncate(res.get('stdout', '')),
        'stderr': truncate(res.get('stderr', '')),
    })
    return record


class PlayStages:
    """One stage per play, timed between play boundaries, independent of parallelism."""

    MAX_STAGES = 100

    def __init__(self, progress: Callable[[dict], None], mask: Callable[[str], str]) -> None:
        self.progress = progress
        self.mask = mask
        self.rows: list[dict] = []
        self.summary: dict = {'stages': self.rows}
        self.hosts: set[str] = set()
        self.tasks: set[str] = set()
        self.current: dict | None = None
        self.play_id = ''
        self.next_update = 0.0

    def boundary(self, event: dict) -> None:
        data = event.get('event_data') or {}
        # ansible-runner appends _2, _3, ... to repeated play UUIDs for serial batches.
        play_id = str(data.get('play_uuid') or '').partition('_')[0]
        if event['event'] == 'playbook_on_play_start' and play_id and play_id == self.play_id:
            return
        self.play_id = play_id
        stamp = _parse_time(event.get('created'))
        if stamp and stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        now = stamp.timestamp() if stamp else time.time()
        if self.current is not None:
            self.current['duration'] = round(max(0, now - self.current['start']), 3)
            self.current = None
        if event['event'] == 'playbook_on_stats':
            return
        if len(self.rows) >= self.MAX_STAGES:
            if not self.summary.get('stages_truncated'):
                self.summary['stages_truncated'] = True
                self.progress(self.summary)
            return
        name = data.get('play') or data.get('name') or data.get('pattern') or ''
        self.hosts.clear()
        self.tasks.clear()
        self.current = {
            'name': truncate(self.mask(str(name)), 160), 'start': now, 'duration': None,
            'hosts': 0, 'tasks': 0, 'counts': {},
        }
        self.rows.append(self.current)
        self.next_update = 0
        self.publish()

    def record(self, host: str, data: dict, status: str = '') -> None:
        row = self.current
        if row is None:
            return
        self.hosts.add(host)
        task_id = str(data.get('task_uuid') or '').partition('_')[0]
        self.tasks.add(task_id or str(data.get('task') or ''))
        row.update(hosts=len(self.hosts), tasks=len(self.tasks))
        if status:
            counts = row['counts']
            counts[status] = counts.get(status, 0) + 1
        self.publish()

    def publish(self) -> None:
        # The detail page polls every three seconds. Avoid writing once per host.
        now = time.monotonic()
        if now >= self.next_update:
            self.next_update = now + 3
            self.progress(self.summary)


class HostEventRecorder:
    """Bounded task outcomes and timing per host, fed by the callback's handlers."""

    def __init__(self) -> None:
        self.stages: PlayStages | None = None
        self.hosts: dict[str, dict] = {}

    def _host(self, host: str) -> dict:
        return self.hosts.setdefault(host, {'tasks': [], 'start': None, 'end': None, 'dropped': 0})

    def started(self, host: str, event_data: dict) -> None:
        if not host:
            return
        if self.stages:
            self.stages.record(host, event_data)
        self._touch(self._host(host), event_data.get('start'), None)

    def record(self, host: str | None, status: str, event_data: dict, res: dict | None) -> None:
        if not host:
            return
        if self.stages:
            outcome = 'changed' if status == 'ok' and res and res.get('changed') else status
            self.stages.record(host, event_data, outcome)
        item = self._host(host)
        self._touch(item, event_data.get('start'), event_data.get('end'))
        tasks = item['tasks']
        failure = status in FAILED_TASK_STATUSES
        limit = MAX_TASKS_PER_HOST + (MAX_FAILURE_OVERFLOW if failure else 0)
        if len(tasks) >= limit:
            item['dropped'] += 1
            return
        tasks.append(task_record(status, event_data, res or {}))

    @staticmethod
    def _touch(item: dict, start: Any, end: Any) -> None:
        start_at, end_at = _parse_time(start), _parse_time(end)
        if start_at and (item['start'] is None or start_at < item['start']):
            item['start'] = start_at
        if end_at and (item['end'] is None or end_at > item['end']):
            item['end'] = end_at


def collect_host_stats(event_data: dict) -> dict[str, dict[str, int]]:
    """{host: {ok, changed, failures, dark, skipped, rescued, ignored}} from playbook_on_stats."""
    stats: dict[str, dict[str, int]] = {}
    for key in STAT_KEYS:
        values = event_data.get(key) or {}
        if not isinstance(values, dict):
            continue
        for host, count in values.items():
            try:
                count = int(count)
            except (TypeError, ValueError):
                continue
            stats.setdefault(host, dict.fromkeys(STAT_KEYS, 0))[key] = count
    return stats


def counts_from_tasks(tasks: list[dict]) -> dict[str, int]:
    counts: dict[str, int] = dict.fromkeys(STAT_KEYS, 0)
    keys: dict[str, str] = {'ok': 'ok', 'changed': 'changed', 'failed': 'failures', 'unreachable': 'dark',
            'skipped': 'skipped', 'ignored': 'ignored'}
    for task in tasks:
        key = keys.get(str(task.get('status') or ''))
        if key:
            counts[key] += 1
            if key == 'changed':
                counts['ok'] += 1
    return counts


def host_status(counts: dict[str, int]) -> str:
    if counts.get('dark'):
        return 'unreachable'
    if counts.get('failures'):
        return 'failed'
    if counts.get('changed'):
        return 'changed'
    if counts.get('ok'):
        return 'ok'
    if counts.get('skipped'):
        return 'skipped'
    return 'ok'


def host_error(tasks: list[dict]) -> str:
    parts = []
    for task in tasks:
        if task.get('status') not in FAILED_TASK_STATUSES:
            continue
        message = task.get('msg') or task.get('stderr') or ''
        parts.append(f"{task.get('task', '')}: {message}".strip(': '))
    return truncate('; '.join(parts), MAX_ERROR)


def build_host_results(
        recorder: HostEventRecorder, stats: dict[str, dict[str, int]], inventory_hosts: dict[str, dict]
) -> list[dict]:
    """One result per host that ran: counts (from Ansible's stats when it got that far),
    status, timing, error summary and task records. ``inventory_hosts`` maps inventory
    names to ``{'asset_id', 'address'}`` so results link to their assets."""
    results = []
    for host in sorted(set(recorder.hosts) | set(stats)):
        events = recorder.hosts.get(host) or {'tasks': [], 'start': None, 'end': None, 'dropped': 0}
        tasks = events['tasks']
        counts = stats.get(host) or counts_from_tasks(tasks)
        start, end = events['start'], events['end']
        duration = (end - start).total_seconds() if start and end else None
        inventory = inventory_hosts.get(host) or {}
        results.append({
            'host': host,
            'asset_id': inventory.get('asset_id'),
            'address': inventory.get('address') or '',
            'status': host_status(counts),
            **{key: counts.get(key, 0) for key in STAT_KEYS},
            'date_start': start,
            'date_finished': end,
            'duration': duration,
            'error': host_error(tasks),
            'tasks': tasks,
            'tasks_dropped': events['dropped'],
        })
    return results


def inventory_host_map(data: dict) -> dict[str, dict]:
    """{inventory name: {'asset_id', 'address'}} from a generated JSON inventory."""
    hosts = (data.get('all') or {}).get('hosts') or {}
    result = {}
    for name, host in hosts.items():
        host = host if isinstance(host, dict) else {}
        raw_asset = host.get('jms_asset')
        asset: dict = raw_asset if isinstance(raw_asset, dict) else {}
        result[name] = {
            'asset_id': asset.get('id'),
            'address': asset.get('address') or host.get('ansible_host') or '',
        }
    return result


def exact_host_patterns(hosts: list[str]) -> list[str]:
    """Limit patterns that match exactly these host names (``*``, ``?`` and ``[`` escaped,
    and a leading ``@``, which would match groups)."""
    def escape(name: str) -> str:
        escaped = ''.join(f'[{char}]' if char in '*?[' else char for char in name)
        return '[@]' + escaped[1:] if escaped.startswith('@') else escaped
    return [escape(host) for host in hosts]
