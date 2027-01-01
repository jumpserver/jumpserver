"""Entry files and the layout of Playbook and script projects.

A project may hold several playbooks at its top level; a job names the one it runs
(`Job.playbook_entry`). An empty entry keeps the historical behaviour: the first of
`main.yml`, `main.yaml` or `main`.

Entries are top-level files only. Ansible resolves `roles/`, `group_vars/` and
`host_vars/` relative to the playbook file, so playbooks in subdirectories would not
see the project's roles without changing the roles path.
"""
import os
import re

import yaml
from django.utils.translation import gettext as _

ENTRY_EXTENSIONS = ('.yml', '.yaml')
LEGACY_ENTRY_NAMES = ('main.yml', 'main.yaml', 'main')
MAX_ENTRY_LENGTH = 128
# Entries are parsed to tell playbooks from variable files; larger files are skipped.
MAX_ENTRY_SIZE = 1024 * 1024
ENTRY_NAME_PATTERN = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]*$')

# Directories of the standard Ansible project layout that runs keep.
STANDARD_DIRECTORIES = ('roles', 'group_vars', 'host_vars', 'tasks', 'handlers', 'vars',
                        'defaults', 'templates', 'files', 'meta')

PLAY_KEYS = ('hosts', 'import_playbook', 'ansible.builtin.import_playbook')


class PlaybookEntryError(ValueError):
    """An entry a run cannot use; the message is shown to users."""


def default_entry(work_dir: str) -> str:
    """The legacy entry of a project, or '' when it has none."""
    try:
        names = set(os.listdir(work_dir))
    except OSError:
        return ''
    for name in LEGACY_ENTRY_NAMES:
        path = os.path.join(work_dir, name)
        if name in names and os.path.isfile(path) and not os.path.islink(path):
            return name
    return ''


def check_entry_name(entry) -> str:
    """Validate the form of an entry: a top-level `.yml`/`.yaml` file name."""
    if not isinstance(entry, str):
        raise PlaybookEntryError(_('The entry must be a file name'))
    entry = entry.strip()
    if not entry:
        return ''
    if (
        len(entry) > MAX_ENTRY_LENGTH
        or not ENTRY_NAME_PATTERN.match(entry)
        or not entry.lower().endswith(ENTRY_EXTENSIONS)
    ):
        raise PlaybookEntryError(
            _('The entry must be a .yml or .yaml file at the top level of the playbook')
        )
    return entry


def resolve_entry(work_dir: str, entry: str) -> str:
    """The entry a run uses: the named file, or the legacy entry when none is named.

    Raises PlaybookEntryError when the file is missing, is a link or is outside the
    project.
    """
    entry = check_entry_name(entry)
    if not entry:
        entry = default_entry(work_dir)
        if not entry:
            raise PlaybookEntryError(_('The playbook has no main.yml; choose an entry file'))
        return entry
    root = os.path.realpath(work_dir)
    path = os.path.join(root, entry)
    if (
        os.path.islink(path)
        or not os.path.isfile(path)
        or os.path.dirname(os.path.realpath(path)) != root
    ):
        raise PlaybookEntryError(_('Entry file not found in the playbook: {}').format(entry))
    return entry


def count_plays(path: str) -> int:
    """How many plays a YAML file holds; 0 when it is not a playbook."""
    try:
        if os.path.getsize(path) > MAX_ENTRY_SIZE:
            return 0
        with open(path, 'r', encoding='utf-8') as f:
            data = yaml.safe_load(f)
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return 0
    if not isinstance(data, list) or not data:
        return 0
    if not all(isinstance(item, dict) and any(key in item for key in PLAY_KEYS) for item in data):
        return 0
    return len(data)


def list_entries(work_dir: str) -> list[dict]:
    """Top-level playbooks of a project. The legacy entry is always listed."""
    legacy = default_entry(work_dir)
    try:
        names = sorted(os.listdir(work_dir))
    except OSError:
        return []
    entries = []
    for name in names:
        path = os.path.join(work_dir, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            check_entry_name(name)
        except PlaybookEntryError:
            if name != legacy:
                continue
        plays = count_plays(path)
        if plays or name == legacy:
            entries.append({'name': name, 'plays': plays, 'is_default': name == legacy})
    return entries


def project_layout(work_dir: str, blocked_names) -> dict:
    """Standard directories present in a project, and what runs leave out."""
    try:
        names = set(os.listdir(work_dir))
    except OSError:
        names = set()
    directories = [
        name for name in STANDARD_DIRECTORIES
        if name in names and os.path.isdir(os.path.join(work_dir, name))
        and not os.path.islink(os.path.join(work_dir, name))
    ]
    blocked = set()
    for root, dirs, files in os.walk(work_dir):
        for name in list(dirs) + files:
            path = os.path.join(root, name)
            rel = os.path.relpath(path, work_dir)
            if os.path.islink(path) or name in blocked_names:
                blocked.add(rel)
                if name in dirs:
                    dirs.remove(name)
    return {'directories': directories, 'excluded': sorted(blocked)}


SCRIPT_MODULES = {'.sh': 'shell', '.bash': 'shell', '.py': 'python', '.ps1': 'win_shell'}
SCRIPT_NAMES = tuple('main' + ext for ext in SCRIPT_MODULES)
MAX_SCRIPT_SIZE = 65536


def script_module(name: str) -> str:
    return SCRIPT_MODULES.get(os.path.splitext(name)[1].lower(), '')


def check_script_name(name: str) -> str:
    parts = name.split('/')
    if (parts[0] == 'root' or len(name) > MAX_ENTRY_LENGTH or not script_module(name)
            or any(not ENTRY_NAME_PATTERN.fullmatch(part) for part in parts)):
        raise PlaybookEntryError(_('Invalid script entry file: {}').format(name))
    return name


def read_script(work_dir: str, entry: str) -> str:
    """Use only the selected text file, never a checkout path as a shell command."""
    path = work_dir
    for part in check_script_name(entry).split('/'):
        path = os.path.join(path, part)
        if os.path.islink(path):
            raise PlaybookEntryError(_('Invalid file path'))
    if not os.path.isfile(path):
        raise PlaybookEntryError(_('Script entry file not found: {}').format(entry))
    try:
        with open(path, encoding='utf-8-sig') as stream:
            text = stream.read(MAX_SCRIPT_SIZE + 1)
    except (OSError, UnicodeError) as exc:
        raise PlaybookEntryError(_('Cannot read script entry: {}').format(entry)) from exc
    if len(text) > MAX_SCRIPT_SIZE or '\x00' in text or not text.strip():
        raise PlaybookEntryError(_('Invalid script content: {}').format(entry))
    return text


def project_entries(work_dir: str, kind: str, configured: str = '') -> tuple[str, list[dict]]:
    """A missing explicit default must never silently select a different program."""
    if kind == 'script':
        entries: list[dict] = []
        for root, dirs, files in os.walk(work_dir):
            dirs[:] = [d for d in dirs if ENTRY_NAME_PATTERN.fullmatch(d) and not os.path.islink(os.path.join(root, d))]
            for name in files:
                path = os.path.join(root, name)
                relative = os.path.relpath(path, work_dir)
                if not script_module(name) or os.path.islink(path) or not os.path.isfile(path):
                    continue
                try:
                    check_script_name(relative)
                except PlaybookEntryError:
                    continue
                entries.append({'name': relative, 'module': script_module(name)})
        entries.sort(key=lambda item: item['name'])
        names = {item['name'] for item in entries}
        default = next((name for name in SCRIPT_NAMES if name in names), '')
    else:
        entries = list_entries(work_dir)
        default = default_entry(work_dir)
    if not default and len(entries) == 1:
        default = entries[0]['name']
    default = configured or default
    for item in entries:
        item['is_default'] = item['name'] == default
    return default, entries
