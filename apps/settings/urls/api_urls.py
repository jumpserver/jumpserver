from __future__ import absolute_import

from django.db.transaction import non_atomic_requests
from django.urls import path
from rest_framework_bulk.routes import BulkRouter

from .. import api
from ..api.replay_certificate import ReplayCertificateAPI

app_name = 'common'
router = BulkRouter()
router.register(r'leak-passwords', api.LeakPasswordViewSet, 'leak-passwords')

urlpatterns = [
    path('replay-certificate/', ReplayCertificateAPI.as_view(), name='replay-certificate'),
    path('secret/clear/', api.ServiceSecretClearAPI.as_view(), name='service-secret-clear'),
    path('auth/secret/clear/', api.AuthSecretClearAPI.as_view(), name='auth-secret-clear'),
    path('oidc/certificate/clear/', api.OIDCCertificateClearAPI.as_view(), name='oidc-certificate-clear'),
    path('mail/testing/', api.MailTestingAPI.as_view(), name='mail-testing'),
    path('mail/certificate/preview/', api.MailCertificatePreviewAPI.as_view(), name='mail-certificate-preview'),
    path('mail/certificate/clear/', api.MailCertificateClearAPI.as_view(), name='mail-certificate-clear'),
    path('mail/password/clear/', api.MailPasswordClearAPI.as_view(), name='mail-password-clear'),
    path('ldap/users/', api.LDAPUserListApi.as_view(), name='ldap-user-list'),
    path('ldap/certificate/preview/', api.LDAPCertificatePreviewAPI.as_view(), name='ldap-certificate-preview'),
    path('ldap/certificate/clear/', api.LDAPCertificateClearAPI.as_view(), name='ldap-certificate-clear'),
    path('ldap/password/clear/', api.LDAPPasswordClearAPI.as_view(), name='ldap-password-clear'),
    path('ldap-ha/certificate/clear/', api.LDAPCertificateClearAPI.as_view(category='ldap_ha'),
         name='ldap-ha-certificate-clear'),
    path('ldap-ha/password/clear/', api.LDAPPasswordClearAPI.as_view(category='ldap_ha'),
         name='ldap-ha-password-clear'),
    path('wecom/testing/', api.WeComTestingAPI.as_view(), name='wecom-testing'),
    path('dingtalk/testing/', api.DingTalkTestingAPI.as_view(), name='dingtalk-testing'),
    path('feishu/testing/', api.FeiShuTestingAPI.as_view(), name='feishu-testing'),
    path('lark/testing/', api.LarkTestingAPI.as_view(), name='lark-testing'),
    path('slack/testing/', api.SlackTestingAPI.as_view(), name='slack-testing'),
    path('sms/<str:backend>/testing/', api.SMSTestingAPI.as_view(), name='sms-testing'),
    path('sms/backend/', api.SMSBackendAPI.as_view(), name='sms-backend'),
    path('vault/certificate/preview/', api.VaultCertificatePreviewAPI.as_view(), name='vault-certificate-preview'),
    path('vault/<str:backend>/testing/', api.VaultTestingAPI.as_view(), name='vault-testing'),
    path('ssh-ca/openbao/testing/', api.SSHCAOpenBaoTestingAPI.as_view(), name='ssh-ca-openbao-testing'),
    path('ssh-ca/openbao/public-key/', api.SSHCAOpenBaoPublicKeyAPI.as_view(), name='ssh-ca-openbao-public-key'),
    path('chatai/models/', api.ChatAIModelsAPI.as_view(), name='chatai-models'),
    path('chatai/testing/', api.ChatAITestingAPI.as_view(), name='chatai-testing'),
    path('vault/sync/', api.VaultSyncDataAPI.as_view(), name='vault-sync'),
    path('vault/restore/', api.VaultRestoreDataAPI.as_view(), name='vault-restore'),
    path('security/block-ip/', api.BlockIPSecurityAPI.as_view(), name='block-ip'),
    path('security/unlock-ip/', api.UnlockIPSecurityAPI.as_view(), name='unlock-ip'),

    path('setting/', api.SettingsApi.as_view(), name='settings-setting'),
    path('setting/search/', api.SettingsSearchAPI.as_view(), name='settings-search'),
    path('logo/', api.SettingsLogoApi.as_view(), name='settings-logo'),
    path('public/', api.PublicSettingApi.as_view(), name='public-setting'),
    # PublicSettingApi inherits the open view and must keep its request transaction.
    path('public/open/', non_atomic_requests(api.OpenPublicSettingApi.as_view()), name='open-public-setting'),
    path('server-info/', api.ServerInfoApi.as_view(), name='server-info'),
    path('i18n/<str:name>/', api.ComponentI18nApi.as_view(), name='i18n-data'),
    path('client/compatibility/', non_atomic_requests(api.ClientCompatibilityView.as_view()), name='client-compatibility'),
    path('client/versions/', non_atomic_requests(api.ClientVersionView.as_view()), name='client-version'),
]

urlpatterns += router.urls
