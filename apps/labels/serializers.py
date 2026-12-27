from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import QuerySet
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.exceptions import JMSException
from common.serializers.fields import ObjectRelatedField, LabeledChoiceField
from common.validators import ProjectUniqueValidator
from orgs.mixins.serializers import BulkOrgResourceModelSerializer
from .bindings import Selection
from .const import label_resource_types
from .models import Label, LabeledResource

__all__ = [
    'LabelSerializer', 'LabeledResourceSerializer', 'ContentTypeResourceSerializer',
    'LabelBindingSerializer', 'LabelBindingResultSerializer', 'LabelSelectionSerializer',
    'LabelBindingCountSerializer',
]


class LabelSerializer(BulkOrgResourceModelSerializer):
    class Meta:
        model = Label
        relation_count_fields = {
            'res_count': 'labeled_resources',
        }
        amount_fields = list(relation_count_fields)
        fields = ['id', 'name', 'value', 'color'] + amount_fields + [
            'comment', 'date_created', 'date_updated'
        ]
        read_only_fields = ('date_created', 'date_updated', 'res_count')
        extra_kwargs = {
            'res_count': {'label': _('Resource count')},
        }

    @staticmethod
    def validate_name(value):
        if ':' in value or ',' in value:
            raise serializers.ValidationError(_('Cannot contain ":,"'))
        return value

    def validate_value(self, value):
        return self.validate_name(value)

    @classmethod
    def validate_name_value(cls, name, value):
        serializer = cls(data={'name': name, 'value': value})
        serializer.validators = [
            v for v in serializer.validators
            if not isinstance(v, (serializers.UniqueTogetherValidator, ProjectUniqueValidator))
        ]
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data


def validate_resource_ids(content_type: ContentType, res_ids: list[str]) -> list[str]:
    queryset = LabeledResource.get_resource_queryset(content_type)
    pk = queryset.model._meta.pk
    normalized = []
    invalid = []
    for value in res_ids:
        try:
            key = pk.to_python(value)
            pk.run_validators(key)
        except (ValidationError, ValueError, TypeError):
            invalid.append(value)
        else:
            normalized.append(str(key))
    if invalid:
        raise JMSException(detail=f'{_("Invalid data")}: {", ".join(invalid)}', code='invalid_data')

    visible = queryset.filter(pk__in=normalized).values_list('pk', flat=True)
    missing = set(normalized).difference(map(str, visible))
    if missing:
        raise serializers.ValidationError(_('Unknown resource IDs: %s') % ', '.join(sorted(missing)))
    return normalized


class LabelBindingSerializer(serializers.Serializer):
    res_ids = serializers.ListField(
        child=serializers.CharField(max_length=36),
        allow_empty=True,
        help_text=_('All resource IDs to keep bound. Use an empty array to remove all bindings of this type.'),
    )

    def validate_res_ids(self, value: list[str]) -> list[str]:
        return validate_resource_ids(self.context['view'].content_type, value)


class LabelBindingResultSerializer(serializers.Serializer):
    total = serializers.IntegerField(min_value=0, help_text=_('Number of bound resources.'))


class LabelBindingCountSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    total = serializers.IntegerField(min_value=0)


class LabelSelectionSerializer(serializers.Serializer):
    max_changes = 1000
    include = serializers.ListField(
        child=serializers.CharField(max_length=36), max_length=max_changes, required=False, default=list,
    )
    exclude = serializers.ListField(
        child=serializers.CharField(max_length=36), max_length=max_changes, required=False, default=list,
    )

    def validate(self, attrs: Selection) -> Selection:
        count = len(attrs['include']) + len(attrs['exclude'])
        if set(self.initial_data) - self.fields.keys() or not 0 < count <= self.max_changes:
            raise serializers.ValidationError(_('Invalid data'))
        view = self.context['view']
        for key in ('include', 'exclude'):
            values = attrs[key]
            if values and view.can_assign:
                values = validate_resource_ids(view.content_type, values)
            attrs[key] = list(dict.fromkeys(values))
        if set(attrs['include']).intersection(attrs['exclude']):
            raise serializers.ValidationError(_('Invalid data'))
        return attrs


class LabeledResourceSerializer(serializers.ModelSerializer):
    res_type = LabeledChoiceField(
        choices=[], label=_("Resource type"), source='res_type_id', required=False
    )
    label = ObjectRelatedField(queryset=Label.objects, attrs=('id', 'display_name'), label=_("Label"))
    resource = serializers.CharField(label=_("Resource"), read_only=True)

    class Meta:
        model = LabeledResource
        fields = ('id', 'label', 'res_type', 'res_id', 'date_created', 'resource', 'date_updated')
        read_only_fields = ('id', 'date_created', 'date_updated')

    def validate(self, attrs: dict) -> dict:
        instance = self.instance
        if not isinstance(instance, LabeledResource):
            return attrs
        content_type = instance.res_type
        if 'res_type_id' in attrs:
            content_type = ContentType.objects.get(pk=attrs['res_type_id'])
        res_id = attrs.get('res_id', instance.res_id)
        try:
            attrs['res_id'], = validate_resource_ids(content_type, [res_id])
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({'res_id': exc.detail}) from exc
        bindings = LabeledResource.objects.filter(
            label=attrs.get('label', instance.label), res_type=content_type, res_id=attrs['res_id'],
        )
        if bindings.exclude(pk=instance.pk).exists():
            raise serializers.ValidationError({'res_id': _('This resource already has this tag.')})
        return attrs

    @classmethod
    def setup_eager_loading(cls, queryset: QuerySet[LabeledResource]) -> QuerySet[LabeledResource]:
        """ Perform necessary eager loading of data. """
        queryset = queryset.select_related('label', 'res_type').prefetch_related('resource')
        return queryset

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.set_res_type_choices()

    def set_res_type_choices(self):
        res_type_field = self.fields.get('res_type')
        if not res_type_field:
            return

        res_type_field.choices = [(ct.id, ct.name) for ct in label_resource_types]


class ContentTypeResourceSerializer(serializers.Serializer):
    id = serializers.CharField()
    name = serializers.SerializerMethodField()

    @staticmethod
    def get_name(obj) -> str:
        return str(obj)
