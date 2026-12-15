import ast
import os
import subprocess
import sys
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase


# Run outside the test runner's module cache, before the first HTTP request.
WEB_PROBE = """
import sys
from unittest.mock import patch

from django.db import OperationalError
from django.db.backends.base.base import BaseDatabaseWrapper

from common.signals import django_ready
from jumpserver.const import CONFIG

CONFIG.DEBUG = CONFIG.DEBUG_DEV = False
with (
    patch.object(django_ready, 'send'),
    patch.object(BaseDatabaseWrapper, 'ensure_connection', side_effect=OperationalError),
):
    from jumpserver.asgi import application
    from terminal.startup import CoreTerminal

unexpected = {
    'ansible', 'ops.ansible.runner', 'ops.ansible.runners', 'django_auth_ldap',
    'PIL', 'phonenumbers', 'pycountry', 'pyzipper', 'premailer', 'markdownify',
    'common.utils.ip.ip2region', 'ip2region',
}.intersection(sys.modules)
if unexpected:
    raise AssertionError(sorted(unexpected))
"""


class WebStartupTests(SimpleTestCase):
    def test_asgi_startup_defers_optional_dependencies(self) -> None:
        env = dict(os.environ, DJANGO_SETTINGS_MODULE='jumpserver.settings', XPACK_ENABLED='0')
        env.pop('CELERY_SKIP_CHECKS', None)
        result = subprocess.run(
            [sys.executable, '-c', WEB_PROBE], cwd=settings.APPS_DIR,
            env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_core_models_do_not_eagerly_import_api_layers(self) -> None:
        root = Path(settings.APPS_DIR)
        violations = []
        for app in ('accounts', 'assets', 'ops'):
            for path in (root / app / 'models').rglob('*.py'):
                # Only unconditional module imports. Local and type-only imports are fine.
                for node in ast.parse(path.read_bytes(), filename=str(path)).body:
                    if not isinstance(node, (ast.Import, ast.ImportFrom)):
                        continue
                    prefix = node.module if isinstance(node, ast.ImportFrom) else ''
                    for alias in node.names:
                        name = f'{prefix}.{alias.name}' if prefix else alias.name
                        if {'api', 'serializers', 'views'}.intersection(name.split('.')):
                            violations.append(f'{path.relative_to(root)}:{node.lineno} imports {name}')
        self.assertEqual(violations, [])
