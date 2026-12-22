import ast
from pathlib import Path

from django.test import SimpleTestCase

APP_DIR = Path(__file__).resolve().parent.parent


class DependencyTests(SimpleTestCase):
    def test_workspaces_do_not_import_features(self) -> None:
        """Features such as the job center use workspaces, never the other way round."""
        offenders = []
        for path in APP_DIR.rglob('*.py'):
            if 'migrations' in path.parts:
                continue
            for node in ast.walk(ast.parse(path.read_text())):
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or '']
                elif isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                else:
                    continue
                if any(name == 'ops' or name.startswith('ops.') for name in names):
                    offenders.append(f'{path.relative_to(APP_DIR)}:{node.lineno}')
        self.assertEqual(offenders, [])
