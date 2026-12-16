from contextlib import nullcontext, redirect_stdout
from io import StringIO
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.test import TestCase, override_settings
from django.utils.translation import override

from assets.automations.base.manager import AUTOMATION_LOG_COLORS, AUTOMATION_LOG_COLOR_RESET
from ops.serializers.celery import CeleryTaskExecutionSerializer
from orgs.utils import tmp_to_builtin_org
from terminal.api.virtualapp.provider import AppProviderDeploymentViewSet
from terminal.api.virtualapp.virtualapp import VirtualAppPublicationViewSet
from terminal.automations import deploy_app_provider
from terminal.models import AppProviderDeployment, VirtualApp, VirtualAppPublication
from terminal.serializers import AppProviderDeploymentSerializer, AppProviderSerializer
from terminal.tasks import publish_virtual_app, run_app_provider_deployment


class VirtualAppPublicationLogTests(TestCase):
    def setUp(self) -> None:
        with tmp_to_builtin_org(system=1):
            serializer = AppProviderSerializer(data={'host': {'name': 'provider-one', 'address': '192.0.2.10'}})
            serializer.is_valid(raise_exception=True)
            self.provider = serializer.save()
        app = VirtualApp.objects.create(name='DBX', version='1.0', image_name='example/dbx:v1')
        self.publication = VirtualAppPublication.objects.get(provider=self.provider, app=app)

    def test_deployment_history_identifies_app_and_keeps_host_status_separate(self) -> None:
        host = AppProviderDeployment.objects.create(provider=self.provider, status='success')
        publish = AppProviderDeployment.objects.create(
            provider=self.provider, publication=self.publication, status='failed',
        )
        deployments = AppProviderDeploymentViewSet().get_queryset().filter(provider=self.provider)
        with self.assertNumQueries(1):
            history = AppProviderDeploymentSerializer(deployments, many=True).data
        self.assertEqual({str(row['id']): row['app_name'] for row in history}, {
            str(host.pk): None, str(publish.pk): 'DBX',
        })
        self.assertEqual(self.provider.latest_deployment, host)

    def test_publication_uses_its_own_task_title(self) -> None:
        with (
            patch.object(publish_virtual_app, 'apply_async') as enqueue,
            self.captureOnCommitCallbacks(execute=True),
        ):
            VirtualAppPublicationViewSet.start_publish(self.publication)
        deployment = AppProviderDeployment.objects.get(publication=self.publication)
        enqueue.assert_called_once_with((deployment.pk,), task_id=str(deployment.pk))
        with override('zh'):
            execution = Mock(kwargs={})
            execution.name = publish_virtual_app.name
            self.assertEqual(CeleryTaskExecutionSerializer.get_task_name(execution), '发布虚拟应用')
            execution.name = run_app_provider_deployment.name
            self.assertEqual(CeleryTaskExecutionSerializer.get_task_name(execution), '执行应用发布机部署')

    @patch.object(deploy_app_provider, 'safe_db_connection', new=nullcontext)
    def test_progress_precedes_runner_output_and_localizes_the_result(self) -> None:
        for lang, remote, result in [('zh', True, 'successful'), ('en', False, 'failed')]:
            with (
                self.subTest(lang=lang), override(lang), TemporaryDirectory() as directory,
                override_settings(ANSIBLE_DIR=directory, ANSIBLE_DOCKER_ENABLED=remote),
                patch.object(deploy_app_provider.DeployAppProviderManager, 'generate_inventory', return_value='hosts'),
                patch.object(deploy_app_provider, 'stage_image_archives', return_value={'amd64': {'size': 2 ** 20}}),
                patch.object(deploy_app_provider, 'SuperPlaybookRunner') as runner,
                redirect_stdout(StringIO()) as stream,
            ):
                def run(**kwargs: object) -> Mock:
                    print('PLAY [test]')
                    return Mock(status=result)

                runner.return_value.run.side_effect = run
                deployment = AppProviderDeployment.objects.create(provider=self.provider, publication=self.publication)
                deploy_app_provider.DeployAppProviderManager(deployment).run()
                before, after = stream.getvalue().split('PLAY [test]\n')
                levels = ['info', 'info', 'progress', 'progress']
                if remote:
                    levels.append('progress')
                levels.append('success' if result == 'successful' else 'error')
                for line, level in zip((before + after).splitlines(), levels, strict=True):
                    self.assertTrue(line.startswith(AUTOMATION_LOG_COLORS[level]), line)
                    self.assertTrue(line.endswith(AUTOMATION_LOG_COLOR_RESET), line)
                self.assertIn('DBX 1.0 → provider-one', before)
                self.assertIn('example/dbx:v1', before)
                self.assertIn('1.00 MiB', before)
                if remote:
                    self.assertIn('任务：发布虚拟应用', before)
                    self.assertIn('▶ 阶段：正在向 Ansible 执行器传输文件', before)
                    self.assertIn('✓ provider-one：已发布 DBX 1.0', after)
                else:
                    self.assertIn('Task: Publish virtual app', before)
                    self.assertIn('Stage: Preparing image', before)
                    self.assertNotIn('Sending files', before)
                    self.assertIn('✗ provider-one: failed to publish DBX 1.0', after)
