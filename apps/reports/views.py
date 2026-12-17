from django.utils.translation import gettext_lazy as _

charts_map = {
    "UserLoginReport": {
        "title": _('User login report'),
        "path": "/ui/#/reports/users/user-activity"
    },
    "UserChangePasswordReport": {
        "title": _('User change password report'),
        "path": "/ui/#/reports/users/change-password"
    },
    "AssetStatistics": {
        "title": _('Asset statistics report'),
        "path": "/ui/#/reports/assets/asset-statistics"
    },
    "AssetReport": {
        "title": _('Asset activity report'),
        "path": "/ui/#/reports/assets/asset-activity"
    },
    "AccountStatistics": {
        "title": _('Account statistics report'),
        "path": "/ui/#/reports/accounts/account-statistics?days=30"
    },
    "AccountAutomationReport": {
        "title": _('Account automation report'),
        "path": "/ui/#/reports/accounts/account-automation"
    },
    "ConsoleDashboard": {
        "title": _('ConsoleDashboard'),
        "path": "/ui/#/reports/dashboard/console"
    },
    "AuditsDashboard": {
        "title": _('AuditsDashboard'),
        "path": "/ui/#/reports/dashboard/audits"
    },
    "PamDashboard": {
        "title": _('PamDashboard'),
        "path": "/ui/#/reports/dashboard/pam"
    },
    "ChangeSecretDashboard": {
        "title": _('ChangeSecretDashboard'),
        "path": "/ui/#/reports/dashboard/change-secret"
    }
}
