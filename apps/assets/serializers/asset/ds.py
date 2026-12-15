from django.utils.translation import gettext_lazy as _

from assets.models import DirectoryService
from .common import AssetBulkListSerializer, AssetSerializer

__all__ = ['DSSerializer']


class DSSerializer(AssetSerializer):
    class Meta(AssetSerializer.Meta):
        model = DirectoryService
        list_serializer_class = AssetBulkListSerializer
        fields = AssetSerializer.Meta.fields + [
            'domain_name',
        ]
        extra_kwargs = {
            **AssetSerializer.Meta.extra_kwargs,
            'domain_name': {
                'help_text': _('The domain part used by the directory service (e.g., AD) and appended to '
                               'the username during login, such as example.com in user@example.com.'),
                'label': _('Domain name')
            }
        }
