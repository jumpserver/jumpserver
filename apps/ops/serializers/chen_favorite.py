from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from ..const import Scope
from ..models import ChenFavorite

__all__ = ['ChenFavoriteSerializer']


class ChenFavoriteSerializer(serializers.ModelSerializer):
    is_owner = serializers.SerializerMethodField()
    is_legacy = serializers.BooleanField(read_only=True)

    class Meta:
        model = ChenFavorite
        fields = (
            'id', 'name', 'content', 'module', 'scope', 'date_created', 'date_updated', 'is_owner', 'is_legacy',
        )
        extra_kwargs = {'content': {'trim_whitespace': False, 'required': True}}

    def get_is_owner(self, obj: ChenFavorite) -> bool:
        return obj.creator_id == self.context['request'].user.pk

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if self.instance:
            if self.instance.is_legacy:
                raise serializers.ValidationError(_('Save a new favorite to edit a legacy snippet.'))
            if attrs.get('module', self.instance.module) != self.instance.module:
                raise serializers.ValidationError({'module': _('Cannot change the favorite module.')})
            module = self.instance.module
        else:
            module = attrs['module']

        if module == ChenFavorite.Module.mongodb_filter:
            attrs['scope'] = Scope.private
        else:
            if not attrs.get('name', getattr(self.instance, 'name', '')):
                raise serializers.ValidationError({'name': _('Enter a favorite name.')})
            if not attrs.get('content', getattr(self.instance, 'content', '')).strip():
                raise serializers.ValidationError({'content': _('Enter a SQL statement.')})
        return attrs
