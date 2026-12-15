import ast
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase


class ModelImportTests(SimpleTestCase):
    def test_models_do_not_import_serializers_or_views(self) -> None:
        root = Path(settings.APPS_DIR)
        violations = []
        for path in [*root.glob('*/models.py'), *root.glob('*/models/**/*.py')]:
            if not path.relative_to(root).parts[0].isidentifier():
                continue
            tree = ast.parse(path.read_bytes(), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom):
                    names = [f'{node.module or ""}.{alias.name}' for alias in node.names]
                elif isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                else:
                    continue
                for name in names:
                    if {'serializers', 'views'} & set(name.split('.')):
                        violations.append(f'{path.relative_to(root)}:{node.lineno} imports {name}')
        self.assertEqual(violations, [])

    def test_automation_models_resolve_their_registered_tasks(self) -> None:
        from accounts.models.automations.base import AccountBaseAutomation
        from accounts.tasks import execute_account_automation_task
        from assets.models.automations.base import AssetBaseAutomation
        from assets.tasks import execute_asset_automation_task

        for model, task in (
            (AssetBaseAutomation, execute_asset_automation_task),
            (AccountBaseAutomation, execute_account_automation_task),
        ):
            with self.subTest(model=model):
                automation = model()
                self.assertIs(automation.execute_task, task)
                self.assertEqual(automation.get_register_task()[1], task.name)
