"""Exercise the CI checker in an isolated Git repository with real Pyright."""
import subprocess
import unittest
from contextlib import chdir, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory

from utils.check_python_types import check


class CheckPythonTypesTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(chdir(directory))
        self.git('init', '-q')
        Path('pyproject.toml').write_text('[tool.pyright]\ntypeCheckingMode = "basic"\n')
        Path('apps/example').mkdir(parents=True)
        self.module = Path('apps/example/module.py')
        self.original = 'first: int = "bad"\n' + 'pass\n' * 12
        self.module.write_text(self.original)
        self.git('add', '.')
        self.git('-c', 'user.name=Test', '-c', 'user.email=test@example.org', 'commit', '-qm', 'base')

    @staticmethod
    def git(*args: str) -> None:
        subprocess.run(['git', *args], check=True)

    def run_check(self, expected: int) -> str:
        self.git('add', '-A')
        with redirect_stdout(StringIO()) as output:
            result = check('HEAD')
        self.assertEqual(result, expected, output.getvalue())
        return output.getvalue()

    def test_skip_deleted_and_unrelated_files(self) -> None:
        self.module.unlink()
        Path('other.py').write_text(self.original)
        Path('apps/data.txt').write_text(self.original)
        self.assertIn('No changed', self.run_check(0))

    def test_new_file_is_checked_in_full(self) -> None:
        Path('apps/new.py').write_text(self.original)
        self.assertIn('apps/new.py:1:', self.run_check(1))

    def test_rename_and_line_shift_preserve_existing_errors(self) -> None:
        renamed = self.module.rename('apps/example/renamed.py')
        renamed.write_text('# header\n' + self.original)
        self.assertIn('0 new error', self.run_check(0))

    def test_same_message_on_a_different_statement_is_new(self) -> None:
        self.module.write_text('second: int = "bad"\n')
        self.assertIn('1 new error', self.run_check(1))

    def test_additional_occurrence_is_reported(self) -> None:
        self.module.write_text(self.original + 'def example():\n    first: int = "bad"\n')
        self.assertIn('1 new error', self.run_check(1))
