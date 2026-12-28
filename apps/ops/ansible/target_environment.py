"""Add references to the managed host's task environment in a private project only."""
import json
from pathlib import Path
from typing import Any

import yaml
from django.utils.translation import gettext as _
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode


def environment_refs(names: set[str]) -> dict[str, str]:
    from ops.job_inputs import check_remote_name
    return {check_remote_name(name): '{{ jms_' + name + ' }}' for name in sorted(names)}


def stage_command(kwargs: dict[str, Any], names: set[str]) -> Path:
    """The ad-hoc CLI has no environment keyword. Run one equivalent remote task."""
    module = kwargs.pop('module')
    if module not in ('shell', 'command', 'script', 'ansible.windows.win_shell'):
        raise ValueError(_('This module does not support target environment variables'))
    play = {
        'hosts': kwargs.pop('host_pattern'), 'gather_facts': False,
        'environment': environment_refs(names),
        'tasks': [{module: kwargs.pop('module_args')}],
    }
    project = Path(kwargs['private_data_dir']) / 'project'
    project.mkdir(mode=0o700, exist_ok=True)
    entry = project / 'command.json'
    with entry.open('x', encoding='utf-8') as handle:
        entry.chmod(0o600)
        json.dump([play], handle)
    kwargs['playbook'] = entry.name
    return entry


def stage_environment(root: Path, entry: str, names: set[str]) -> None:
    """Preserve Ansible tags and aliases without constructing user-supplied objects."""
    root = root.resolve()
    seen: set[Path] = set()
    refs = environment_refs(names)

    def inject(path: Path) -> None:
        path = path.resolve()
        if path in seen:
            return
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(_('Cannot apply the environment to this playbook import'))
        seen.add(path)
        plays = yaml.compose(path.read_text(encoding='utf-8'), Loader=yaml.SafeLoader)
        if not isinstance(plays, SequenceNode):
            raise ValueError(_('Expected a list of plays'))
        for play in plays.value:
            if not isinstance(play, MappingNode):
                raise ValueError(_('Expected a list of plays'))
            fields = {k.value: (k, v) for k, v in play.value if isinstance(k, ScalarNode)}
            imported = fields.get('import_playbook') or fields.get('ansible.builtin.import_playbook')
            if imported:
                if not isinstance(imported[1], ScalarNode):
                    raise ValueError(_('Cannot apply the environment to this playbook import'))
                inject(path.parent / imported[1].value)
                continue
            env = yaml.compose(json.dumps(refs), Loader=yaml.SafeLoader)
            if not isinstance(env, MappingNode):
                raise ValueError(_('Invalid input mapping'))
            if 'environment' in fields:
                key, current = fields['environment']
                existing: list[Node] = current.value if isinstance(current, SequenceNode) else [current]
                play.value.remove((key, current))
                # Task and play-specific environment settings take precedence.
                play.value.append((key, SequenceNode('tag:yaml.org,2002:seq', [env, *existing])))
            else:
                play.value.append((ScalarNode('tag:yaml.org,2002:str', 'environment'), env))
        path.write_text(yaml.serialize(plays), encoding='utf-8')

    inject(root / entry)
