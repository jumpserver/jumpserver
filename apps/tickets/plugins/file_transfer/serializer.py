from typing import Any
from uuid import UUID

from django.db.models import QuerySet
from django.utils.translation import gettext_lazy as _
from accounts.models import Account
from .permissions import AccountAccess, base_access
from rest_framework import serializers

from ..resources import AssetAccountRequestSerializer


class RequestSerializer(AssetAccountRequestSerializer):
    accounts = serializers.ListField(child=serializers.CharField(max_length=128), allow_empty=False,
                                    max_length=1, label=_('Account'),
                                    style={'resource': 'account', 'depends_on': 'asset'})
    direction = serializers.ChoiceField(choices=[('upload', _('Upload')), ('download', _('Download'))], label=_('Direction'))
    paths = serializers.ListField(child=serializers.CharField(max_length=4096), allow_empty=True,
                                 max_length=20, required=False, default=list, label=_('File paths'))
    target_directory = serializers.CharField(max_length=4096, required=False, allow_blank=True, default='',
                                            label=_('Target directory'))
    files = serializers.ListField(child=serializers.UUIDField(), max_length=20, required=False, default=list,
                                  label=_('Files'))
    duration = serializers.IntegerField(min_value=60, max_value=86400, default=3600, label=_('Validity (seconds)'))

    invalid_accounts_message = _('Select active accounts with existing access.')

    def transfer_accounts(self, asset_id: UUID | str) -> dict[str, AccountAccess]:
        from assets.models import Asset
        asset = Asset.objects.filter(pk=asset_id, org_id=self.context['org_id'], is_active=True,
                                     platform__category='host', platform__type__in=['linux', 'windows']).first()
        access = base_access(self.context['request'].user, asset) if asset else {}
        return {pk: item for pk, item in access.items() if item['transfer_protocol']}

    def get_accounts(self, asset_id: UUID | str) -> QuerySet[Account]:
        return super().get_accounts(asset_id).filter(pk__in=self.transfer_accounts(asset_id), is_active=True)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        from django.utils import timezone
        from tickets.models import TicketTransferFile
        from .policy import validate_path
        attrs = super().validate(attrs)
        matches = [item for item in self.transfer_accounts(attrs['asset']).values()
                   if item['username'] == attrs['accounts'][0]]
        if len(matches) != 1:
            raise serializers.ValidationError({'accounts': _('Select an unambiguous password or SSH key account.')})
        protocol = matches[0]['transfer_protocol']
        windows = protocol == 'winrm'
        svnc = protocol == 'svnc'
        if attrs['direction'] == 'upload':
            if not attrs['files'] or not attrs['target_directory'] or attrs['paths']:
                raise serializers.ValidationError(_('Provide files and a target directory for upload.'))
            attrs['target_directory'] = validate_path(attrs['target_directory'], windows=windows, svnc=svnc)
            ids = attrs['files']
            files = TicketTransferFile.objects.filter(
                pk__in=ids, owner=self.context['request'].user, org_id=self.context['org_id'],
                kind='upload', ticket__isnull=True, purged_at__isnull=True, expires_at__gt=timezone.now(),
            )
            if len(set(ids)) != len(ids) or files.count() != len(ids):
                raise serializers.ValidationError({'files': _('Upload available files belonging to this organization.')})
            names = list(files.values_list('name', flat=True))
            if windows:
                for name in names:
                    validate_path(attrs['target_directory'] + '\\' + name, windows=True)
            if svnc:
                for name in names:
                    validate_path('/' + name, svnc=True)
            if windows or svnc:
                names = [name.casefold() for name in names]
            if len(set(names)) != len(ids):
                raise serializers.ValidationError({'files': _('Duplicate file names are not allowed.')})
        else:
            if not attrs['paths'] or attrs['files'] or attrs['target_directory']:
                raise serializers.ValidationError(_('Provide exact file paths for download.'))
            attrs['paths'] = [validate_path(path, windows=windows, svnc=svnc) for path in attrs['paths']]
            paths = [path.casefold() if windows or svnc else path for path in attrs['paths']]
            if (len(set(paths)) != len(paths) or '/' in paths or
                    (windows and any(len(path) == 3 for path in paths))):
                raise serializers.ValidationError({'paths': _('Provide distinct file paths.')})
        return attrs
