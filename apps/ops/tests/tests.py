from unittest.mock import Mock, PropertyMock, patch

from django.test import SimpleTestCase

from ops.celery.logger import CeleryTaskLoggerHandler
from ops.models.job import JobExecution, JMSPermedInventory, check_upload_permission
from perms.const import ActionChoices


class CheckUploadPermissionTestCase(SimpleTestCase):
    @patch('ops.models.job.PermAssetDetailUtil')
    def test_missing_account_keeps_no_account_error(self, perm_util_cls):
        host = check_upload_permission(
            {'error': 'No account available'},
            user=Mock(),
            asset=Mock(),
            account=None,
        )

        self.assertEqual(host['error'], 'No account available')
        perm_util_cls.assert_not_called()

    def test_classified_hosts_applies_callback_and_keeps_error_asset_id(self) -> None:
        asset = Mock(id='asset-id')
        platform = Mock()
        platform.automation.ansible_enabled = True
        inventory = JMSPermedInventory.__new__(JMSPermedInventory)
        inventory.assets = Mock()
        inventory.exclude_hosts = {}
        inventory.exclude_host_details = {}
        inventory.group_by_platform = Mock(return_value={platform: [asset]})
        inventory._get_protocols_by_asset = Mock(return_value={asset.pk: []})
        inventory.select_account = Mock(return_value=Mock())
        inventory.asset_to_host = Mock(return_value={'name': 'asset-1'})
        inventory.host_callback = Mock(
            side_effect=lambda host, **kwargs: {**host, 'error': 'denied'}
        )

        result = inventory.get_classified_hosts('/tmp')

        self.assertEqual(result['error'][0]['id'], 'asset-id')
        self.assertEqual(result['error'][0]['error'], 'denied')
        inventory.host_callback.assert_called_once()

    @patch('ops.models.job.PermAssetDetailUtil')
    def test_check_selected_account_upload_permission(self, perm_util_cls):
        asset = Mock()
        asset.name = 'asset-1'
        asset.protocols.values_list.return_value = ['ssh']
        account = Mock(username='fallback')
        perm_util = perm_util_cls.return_value
        perm_util.check_perm_protocols.return_value = True
        perm_util.check_perm_actions.return_value = False

        host = check_upload_permission(
            {}, user=Mock(), asset=asset, account=account
        )

        self.assertIn('error', host)
        self.assertIn('asset-1', str(host['error']))
        perm_util.check_perm_actions.assert_called_once_with(
            'fallback', [ActionChoices.upload.value]
        )


class JobExecutionACLTestCase(SimpleTestCase):
    def test_run_job_merges_direct_assets_and_node_assets(self):
        from ops.api.job import JobTemplateViewSet

        direct_asset = Mock(id='direct-asset')
        node_asset = Mock(id='node-asset')
        job = Mock(runas='root', team_workspace=None)
        job.nodes.all.return_value = ['node-id']
        job.assets.all.return_value = iter([direct_asset])
        view = JobTemplateViewSet()
        view.request = Mock()
        view._parameters = None
        view.check_login_asset_acls = Mock()

        with (
            patch('ops.utils.UserPermAssetUtil') as perm_util,
            patch('ops.api.job.get_request_ip_or_data', return_value='192.0.2.1'),
            patch('ops.api.job.set_task_to_serializer_data'),
            patch('ops.api.job.transaction.on_commit'),
            patch('ops.api.job.run_parameter_definitions', return_value=[]),
            patch('ops.api.job.resolve_run_parameters', return_value=({}, {})),
        ):
            node_assets = Mock()
            node_assets.exclude.return_value = [node_asset]
            perm_util.return_value.get_node_all_assets.return_value = (Mock(), node_assets)
            view.run_job(job, Mock())

        view.check_login_asset_acls.assert_called_once_with(
            view.request.user, [direct_asset, node_asset], 'root', '192.0.2.1',
        )

    @patch('ops.models.job.DataMaskingRule.filter_queryset', return_value=[])
    @patch('ops.models.job.CommandFilterACL.filter_queryset', return_value=[])
    def test_node_expanded_assets_are_checked(self, command_filter, data_masking):
        asset = Mock()
        asset.protocols.all.return_value = []
        job = Mock(type='adhoc', runas='root', args='', workspace_id=None)
        job.assets.all.return_value = []
        execution = JobExecution()
        execution.__dict__['inventory'] = Mock(assets=[asset])

        with patch.object(
            JobExecution, 'current_job', new_callable=PropertyMock,
            return_value=job,
        ):
            execution.check_assets_acls()

        data_masking.assert_called_once_with(
            user=execution.creator,
            asset=asset,
            is_active=True,
            account_username='root',
        )
        command_filter.assert_called_once_with(
            user=execution.creator,
            asset=asset,
            is_active=True,
            account_username='root',
        )


class CeleryTaskLoggerHandlerTestCase(SimpleTestCase):
    def test_hides_account_risk_check_lock_messages(self):
        messages = (
            "Acquire Lock('lock:{account-risk-check:org-id}').",
            "Acquired Lock('lock:{account-risk-check:org-id}').",
            "Release Lock('lock:{account-risk-check:org-id}').",
            "Released Lock('lock:{account-risk-check:org-id}').",
        )

        for message in messages:
            with self.subTest(message=message):
                record = Mock()
                record.getMessage.return_value = message
                self.assertTrue(
                    CeleryTaskLoggerHandler.is_internal_automation_message(
                        record
                    )
                )

    def test_keeps_account_risk_check_user_messages(self):
        record = Mock()
        record.getMessage.return_value = (
            'Enabled account security check: password strength'
        )

        self.assertFalse(
            CeleryTaskLoggerHandler.is_internal_automation_message(record)
        )
