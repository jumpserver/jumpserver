import subprocess
import sys
from pathlib import Path

from django.test import SimpleTestCase


class PackageExportTests(SimpleTestCase):
    def test_utility_imports_before_django_setup(self) -> None:
        # A fresh interpreter detects accidental imports hidden by Django's test setup.
        result = subprocess.run(
            [sys.executable, '-c', """
import sys
from common.utils import get_logger
from ops.ansible import escape_jinja2_syntax

unexpected = {
    'rest_framework.fields', 'ops.ansible.inventory', 'ops.ansible.runner',
    'ops.ansible.runners', 'ops.ansible.docker', 'assets.models',
}.intersection(sys.modules)
if unexpected:
    raise RuntimeError(sorted(unexpected))
"""],
            cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_package_exports_resolve_to_original_objects(self) -> None:
        from common import utils
        from common.utils.crypto import crypto
        from ops import ansible
        from ops.ansible.interface import interface
        from ops.ansible.inventory import JMSInventory
        from ops.ansible.runner import AdHocRunner, PlaybookRunner, SuperPlaybookRunner, UploadFileRunner
        from ops.ansible.runners import AnsibleNativeRunner, BaseRunner

        self.assertIs(utils.crypto, crypto)
        self.assertIs(ansible.interface, interface)
        for cls in (JMSInventory, AdHocRunner, PlaybookRunner, SuperPlaybookRunner, UploadFileRunner,
                    AnsibleNativeRunner, BaseRunner):
            self.assertIn(cls.__name__, dir(ansible))
            self.assertIs(getattr(ansible, cls.__name__), cls)
            self.assertIs(vars(ansible)[cls.__name__], cls)
        with self.assertRaises(AttributeError):
            getattr(ansible, 'UnknownRunner')
