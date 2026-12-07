from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers

from accounts.models.automations.account_match import AccountMatchMixin
from assets.models import Asset, Node
from common.serializers.fields import LabeledChoiceField, ObjectRelatedField


def validate_account_rule(model, attrs, instance=None):
    mode = attrs.get('account_match_mode', getattr(instance, 'account_match_mode', 'exact'))
    usernames = attrs.get('accounts', getattr(instance, 'accounts', []))
    try:
        model.validate_account_rule(mode, usernames)
    except DjangoValidationError as exc:
        raise serializers.ValidationError({'accounts': exc.messages}) from exc


class AccountPreviewSerializer(serializers.Serializer):
    search = serializers.CharField(required=False, allow_blank=True, default='', max_length=256)
    offset = serializers.IntegerField(min_value=0, default=0)
    limit = serializers.IntegerField(min_value=1, max_value=100, default=10)
    assets = ObjectRelatedField(many=True, required=False, queryset=Asset.objects)
    nodes = ObjectRelatedField(many=True, required=False, queryset=Node.objects)
    accounts = serializers.JSONField()
    account_match_mode = LabeledChoiceField(choices=AccountMatchMixin.MatchMode.choices)

    def validate(self, attrs):
        validate_account_rule(self.context['model'], attrs)
        return attrs
