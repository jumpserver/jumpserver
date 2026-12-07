"""Check tracked Python changes under apps/ against a Git revision."""
import argparse
import json
import shutil
import subprocess
import sys
from collections import Counter
from functools import cache
from pathlib import Path
from tempfile import TemporaryDirectory
from tokenize import open as open_source


def changed_files(base: str) -> dict[str, str | None]:
    """Map each changed path to its previous path, or None for new files."""
    diff = subprocess.check_output([
        'git', 'diff', '--name-status', '-z', '--find-renames', '--diff-filter=AMR',
        base, '--', ':(glob)apps/**/*.py',
    ])
    fields = iter(diff.decode().split('\0')[:-1])
    files = {}
    for status in fields:
        path = next(fields)
        if status.startswith('R'):
            files[next(fields)] = path
        else:
            files[path] = None if status == 'A' else path
    return files


def errors(root: Path, paths: list[str]) -> list[dict]:
    if not paths:
        return []
    result = subprocess.run(
        [sys.executable, '-m', 'pyright', '--outputjson', *paths],
        cwd=root, capture_output=True, text=True,
    )
    if result.stderr:
        print(result.stderr, file=sys.stderr)
    if result.returncode not in (0, 1):
        result.check_returncode()
    report = json.loads(result.stdout)
    diagnostics = [d for d in report['generalDiagnostics'] if d['severity'] == 'error']
    if result.returncode and not diagnostics:
        result.check_returncode()

    @cache
    def source_lines(path: Path) -> list[str]:
        with open_source(path) as source:
            return source.read().split('\n')

    for diagnostic in diagnostics:
        path = Path(diagnostic['file'])
        line = diagnostic['range']['start']['line']
        diagnostic['source'] = source_lines(path)[line].strip()
        diagnostic['file'] = str(path.relative_to(root))
    return diagnostics


def check(base: str) -> int:
    files = changed_files(base)
    if not files:
        print('No changed Python files under apps/.')
        return 0

    root = Path.cwd()
    current = errors(root, list(files))
    old_paths = {path for d in current if (path := files[d['file']]) is not None}
    baseline = Counter()
    if old_paths:
        with TemporaryDirectory() as temp:
            previous = Path(temp).resolve() / 'base'
            subprocess.run(['git', 'worktree', 'add', '--quiet', '--detach', previous, base], check=True)
            try:
                # Use the same configuration and installed dependencies on both sides.
                shutil.copyfile(root / 'pyproject.toml', previous / 'pyproject.toml')
                for d in errors(previous, sorted(old_paths)):
                    baseline[d['file'], d.get('rule'), d['message'], d['source']] += 1
            finally:
                subprocess.run(['git', 'worktree', 'remove', '--force', previous], check=True)

    added = 0
    for d in current:
        # Ignore line shifts, but catch additional occurrences of the same error.
        key = files[d['file']], d.get('rule'), d['message'], d['source']
        if baseline[key]:
            baseline[key] -= 1
            continue
        start = d['range']['start']
        print(f"{d['file']}:{start['line'] + 1}:{start['character'] + 1}: {d['message']}")
        added += 1
    print(f'Checked {len(files)} file(s) under apps/, {added} new error(s).')
    return int(added > 0)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base', help='Git revision to compare against')
    sys.exit(check(parser.parse_args().base))
