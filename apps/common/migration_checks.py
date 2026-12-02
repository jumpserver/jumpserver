"""Database-free migration-number validation shared by startup and CI."""
import ast
import re
import tokenize
from collections import defaultdict
from os import PathLike
from pathlib import Path


def is_squashed(path: str | PathLike[str]) -> bool:
    with tokenize.open(path) as source:
        tree = ast.parse(source.read(), filename=str(path))
    for node in tree.body:
        if not isinstance(node, ast.ClassDef) or node.name != 'Migration':
            continue
        for statement in node.body:
            if isinstance(statement, ast.Assign):
                targets = statement.targets
            elif isinstance(statement, ast.AnnAssign):
                targets = [statement.target]
            else:
                continue
            if any(isinstance(target, ast.Name) and target.id == 'replaces' for target in targets):
                # ponytail: generated squashes declare a literal replaces list/tuple.
                # If dynamic replacements are introduced, use Django's MigrationLoader.
                return isinstance(statement.value, (ast.List, ast.Tuple)) and bool(statement.value.elts)
    return False


def check_migration_numbers(apps_dir: str | PathLike[str]) -> None:
    root = Path(apps_dir).resolve()
    if not root.is_dir():
        raise ValueError(f'App directory does not exist: {root}')
    migrations = defaultdict(list)
    for path in sorted(root.rglob('migrations/*.py')):
        match = re.match(r'([0-9]+)_', path.name)
        if match and not is_squashed(path):
            migrations[(path.parent, int(match[1]))].append(path.name)
    duplicates = {key: names for key, names in migrations.items() if len(names) > 1}
    if duplicates:
        lines = ['Duplicate migration numbers found:']
        for (directory, number), names in sorted(duplicates.items()):
            lines.append(f'  {directory.relative_to(root.parent)}: {number:04d}')
            lines.extend(f'    {name}' for name in names)
        raise ValueError('\n'.join(lines))
