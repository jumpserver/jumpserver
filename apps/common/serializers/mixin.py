import sys
from collections import defaultdict, OrderedDict
from typing import TYPE_CHECKING

if sys.version_info.major >= 3 and sys.version_info.minor >= 10:
    from collections.abc import Iterable
else:
    from collections import Iterable
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Count, NOT_PROVIDED, OneToOneField
from django.utils.translation import gettext, gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.fields import SkipField, empty
from rest_framework.settings import api_settings
from rest_framework.utils import html
from rest_framework_bulk.serializers import BulkListSerializer

from common.db.fields import EncryptMixin
from common.serializers.fields import (
    EncryptedField,
    LabeledChoiceField,
    ObjectRelatedField,
    LabelRelatedField,
)

if TYPE_CHECKING:
    from labels.mixins import LabeledMixin

__all__ = [
    "BulkSerializerMixin",
    "BulkListSerializerMixin",
    "CommonSerializerMixin",
    "CommonBulkSerializerMixin",
    "SecretReadableMixin",
    "SecretReadableCheckMixin",
    "CommonModelSerializer",
    "CommonBulkModelSerializer",
    "RelationCountMixin",
    "ResourceLabelsMixin",
]


class SecretReadableCheckMixin(serializers.Serializer):
    """
    根据 SECURITY_DISABLE_VIEW_SECRET 配置控制密码字段的可读性
    当配置为 True 时，密码字段返回 <REDACTED>
    """

    def to_representation(self, instance):
        ret = super().to_representation(instance)

        if settings.SECURITY_DISABLE_VIEW_SECRET:
            secret_fields = getattr(self.Meta, 'secret_fields', ['secret'])
            for field_name in secret_fields:
                if field_name in ret:
                    ret[field_name] = '<REDACTED>'
        return ret


class SecretReadableMixin(serializers.Serializer):
    """加密字段 (EncryptedField) 可读性"""

    def __init__(self, *args, **kwargs):
        super(SecretReadableMixin, self).__init__(*args, **kwargs)
        if not hasattr(self, "Meta") or not hasattr(self.Meta, "extra_kwargs"):
            return
        extra_kwargs = self.Meta.extra_kwargs
        for field_name, serializer_field in self.fields.items():
            if not isinstance(serializer_field, EncryptedField):
                continue
            if field_name not in extra_kwargs:
                continue
            field_extra_kwargs = extra_kwargs[field_name]
            if "write_only" not in field_extra_kwargs:
                continue
            serializer_field.write_only = field_extra_kwargs['write_only']
        self.remove_spec_info_field()

    def remove_spec_info_field(self):
        request = self.context.get('request')
        if not request:
            return

        _format = request.query_params.get('format')
        if _format not in ['csv', 'xlsx']:
            return
        self.fields.pop('spec_info', None)


class BulkSerializerMixin(object):
    """
    Become rest_framework_bulk not support uuid as a primary key
    so rewrite it. https://github.com/miki725/django-rest-framework-bulk/issues/66
    """

    def to_internal_value(self, data):

        ret = super(BulkSerializerMixin, self).to_internal_value(data)

        id_attr = getattr(self.Meta, "update_lookup_field", "id")
        if self.context.get("view"):
            request_method = getattr(
                getattr(self.context.get("view"), "request"), "method", ""
            )
            # add update_lookup_field field back to validated data
            # since super by default strips out read-only fields
            # hence id will no longer be present in validated_data
            if all(
                    [
                        isinstance(self.root, BulkListSerializer),
                        id_attr,
                        request_method in ("PUT", "PATCH"),
                    ]
            ):
                id_field = self.fields.get("id") or self.fields.get("pk")
                if data.get("id"):
                    id_value = id_field.to_internal_value(data.get("id"))
                else:
                    id_value = id_field.to_internal_value(data.get("pk"))
                ret[id_attr] = id_value
        return ret

    def run_validation(self, data=empty):
        """
        批量创建时，获取到的self.initial_data是list，
        所以想用一个属性来存放当前操作的数据集，在validate_field中使用
        :param data:
        :return:
        """
        # 只有批量创建的时候，才需要重写 initial_data
        if self.parent:
            self.initial_data = data
        return super().run_validation(data)

    @classmethod
    def many_init(cls, *args, **kwargs):
        from .common import AdaptedBulkListSerializer

        meta = getattr(cls, "Meta", None)
        assert meta is not None, "Must have `Meta`"
        if not hasattr(meta, "list_serializer_class"):
            meta.list_serializer_class = AdaptedBulkListSerializer
        return super(BulkSerializerMixin, cls).many_init(*args, **kwargs)


class BulkListSerializerMixin:
    """
    Become rest_framework_bulk doing bulk update raise Exception:
    'QuerySet' object has no attribute 'pk' when doing bulk update
    so rewrite it .
    https://github.com/miki725/django-rest-framework-bulk/issues/68
    """

    def to_internal_value(self, data):
        """
        List of dicts of native values <- List of dicts of primitive datatypes.
        """
        if self.instance is None:
            return super().to_internal_value(data)

        if html.is_html_input(data):
            data = html.parse_html_list(data)

        if not isinstance(data, list):
            message = self.error_messages["not_a_list"].format(
                input_type=type(data).__name__
            )
            raise ValidationError(
                {api_settings.NON_FIELD_ERRORS_KEY: [message]}, code="not_a_list"
            )

        if not self.allow_empty and len(data) == 0:
            if self.parent and self.partial:
                raise SkipField()

            message = self.error_messages["empty"]
            raise ValidationError(
                {api_settings.NON_FIELD_ERRORS_KEY: [message]}, code="empty"
            )

        ret = []
        errors = []

        for item in data:
            try:
                # prepare child serializer to only handle one instance
                if "id" in item:
                    pk_attr = "id"
                elif "pk" in item:
                    pk_attr = "pk"
                else:
                    raise ValidationError(gettext("id or pk not in data"))
                pk = item[pk_attr]
                id_field = self.child.fields.get("id") or self.child.fields.get("pk")
                if id_field is not None:
                    try:
                        # Validate even read-only IDs before using them in an ORM lookup.
                        pk = id_field.to_internal_value(pk)
                    except ValidationError as exc:
                        raise ValidationError({pk_attr: exc.detail}) from exc
                child = self.instance.get(pk=pk)
                self.child.instance = child
                self.child.initial_data = item
                # raw
                validated = self.child.run_validation(item)
            except ValidationError as exc:
                errors.append(exc.detail)
            except ObjectDoesNotExist as e:
                errors.append(e)
            else:
                ret.append(validated)
                errors.append({})

        if any(errors):
            raise ValidationError(errors)

        return ret

    def create(self, validated_data):
        ModelClass = self.child.Meta.model
        use_model_bulk_create = getattr(self.child.Meta, "use_model_bulk_create", False)
        model_bulk_create_kwargs = getattr(
            self.child.Meta, "model_bulk_create_kwargs", {}
        )

        if use_model_bulk_create:
            to_create = [ModelClass(**attrs) for attrs in validated_data]
            objs = ModelClass._default_manager.bulk_create(
                to_create, **model_bulk_create_kwargs
            )
            return objs
        else:
            return super().create(validated_data)


class BaseDynamicFieldsPlugin:
    def __init__(self, serializer):
        self.serializer = serializer

    def can_dynamic(self):
        try:
            request = self.serializer.context["request"]
            method = request.method
        except (AttributeError, TypeError, KeyError):
            # The serializer was not initialized with request context.
            return False

        if method != "GET":
            return False
        return True

    def get_request(self):
        return self.serializer.context["request"]

    def get_query_params(self):
        request = self.get_request()
        try:
            query_params = request.query_params
        except AttributeError:
            # DRF 2
            query_params = getattr(request, "QUERY_PARAMS", request.GET)
        return query_params

    def get_exclude_field_names(self):
        return set()


class QueryFieldsMixin(BaseDynamicFieldsPlugin):
    # https://github.com/wimglenn/djangorestframework-queryfields/

    # If using Django filters in the API, these labels mustn't conflict with any model field names.
    include_arg_name = "fields"
    exclude_arg_name = "fields!"

    # Split field names by this string.  It doesn't necessarily have to be a single character.
    # Avoid RFC 1738 reserved characters i.e. ';', '/', '?', ':', '@', '=' and '&'
    delimiter = ","

    def get_exclude_field_names(self):
        query_params = self.get_query_params()
        includes = query_params.getlist(self.include_arg_name)
        include_field_names = {
            name for names in includes for name in names.split(self.delimiter) if name
        }

        excludes = query_params.getlist(self.exclude_arg_name)
        exclude_field_names = {
            name for names in excludes for name in names.split(self.delimiter) if name
        }

        if not include_field_names and not exclude_field_names:
            # No user fields filtering was requested, we have nothing to do here.
            return []

        serializer_field_names = set(self.serializer.fields)
        fields_to_drop = serializer_field_names & exclude_field_names

        if include_field_names:
            fields_to_drop |= serializer_field_names - include_field_names
        return fields_to_drop


class SizedModelFieldsMixin(BaseDynamicFieldsPlugin):
    arg_name = "fields_size"

    def can_dynamic(self):
        if not hasattr(self.serializer, "Meta"):
            return False
        can = super().can_dynamic()
        return can

    def get_exclude_field_names(self):
        query_params = self.get_query_params()
        size = query_params.get(self.arg_name)
        if not size:
            return []
        if size not in ["mini", "small"]:
            return []
        size_fields = getattr(self.serializer.Meta, "fields_{}".format(size), None)
        if not size_fields or not isinstance(size_fields, Iterable):
            return []
        serializer_field_names = set(self.serializer.fields)
        fields_to_drop = serializer_field_names - set(size_fields)
        return fields_to_drop


class XPACKModelFieldsMixin(BaseDynamicFieldsPlugin):
    def get_exclude_field_names(self):
        if settings.XPACK_LICENSE_IS_VALID:
            return set()
        fields_xpack = set(getattr(self.serializer.Meta, "fields_xpack", set()))
        return fields_xpack


class DefaultValueFieldsMixin:
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.set_fields_default_value()

    def set_fields_default_value(self):
        if not hasattr(self, "Meta"):
            return
        if not hasattr(self.Meta, "model"):
            return
        model = self.Meta.model

        for name, serializer_field in self.fields.items():
            if serializer_field.default != empty or serializer_field.required:
                continue
            model_field = getattr(model, name, None)
            if model_field is None:
                continue
            if (
                    not hasattr(model_field, "field")
                    or not hasattr(model_field.field, "default")
                    or model_field.field.default == NOT_PROVIDED
            ):
                continue
            if name == "id":
                continue
            default = model_field.field.default

            if callable(default):
                default = default()
            if default == "":
                continue
            serializer_field.default = default


class DynamicFieldsMixin:
    """
    可以控制显示不同的字段，mini 最少，small 不包含关系
    """

    dynamic_fields_plugins = [
        QueryFieldsMixin,
        SizedModelFieldsMixin,
        XPACKModelFieldsMixin,
    ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        exclude_field_names = set()
        for cls in self.dynamic_fields_plugins:
            plugin = cls(self)
            if not plugin.can_dynamic():
                continue
            exclude_field_names |= set(plugin.get_exclude_field_names())

        for field in exclude_field_names or []:
            self.fields.pop(field, None)


class RelatedModelSerializerMixin:
    serializer_related_field = ObjectRelatedField
    serializer_choice_field = LabeledChoiceField


class SomeFieldsMixin:
    instance: None
    initial_data: dict
    common_fields = (
        "comment",
        "created_by",
        "updated_by",
        "date_created",
        "date_updated",
    )
    secret_fields = ("password", "token", "secret", "key", "private_key")

    def get_initial_value(self, attr, default=None):
        value = self.initial_data.get(attr)
        if value is not None:
            return value
        if self.instance:
            value = getattr(self.instance, attr, default)
            return value
        return default

    @staticmethod
    def order_fields(fields):
        bool_fields = []
        datetime_fields = []
        common_fields = []
        other_fields = []

        for name, field in fields.items():
            to_add = (name, field)
            if isinstance(field, serializers.BooleanField):
                bool_fields.append(to_add)
            elif isinstance(field, serializers.DateTimeField):
                datetime_fields.append(to_add)
            elif name in ("comment", "created_by", "updated_by"):
                common_fields.append(to_add)
            else:
                other_fields.append(to_add)
        _fields = [*other_fields, *bool_fields, *datetime_fields, *common_fields]
        fields = OrderedDict()
        for name, field in _fields:
            fields[name] = field
        return fields

    def get_fields(self):
        fields = super().get_fields()
        fields = self.order_fields(fields)
        secret_readable = isinstance(self, SecretReadableMixin)

        for name, field in fields.items():
            if name == "id":
                field.label = "ID"
            elif isinstance(field, EncryptMixin) and not secret_readable:
                field.write_only = True
        return fields


class RelationCountMixin:
    """
    Attach serializer-declared to-many relation counts in batches.

    ``Meta.relation_count_fields`` values may be a relation name, or a
    dictionary containing ``relation`` plus optional ``filters`` and
    ``excludes``. Many-to-many relations also support ``related_filters`` and
    ``related_excludes``.
    """

    @classmethod
    def get_relation_count_fields(cls):
        return getattr(cls.Meta, 'relation_count_fields', {})

    @staticmethod
    def _get_relation_count_config(model, config):
        if not isinstance(config, dict):
            config = {'relation': config}

        relation_name = config['relation']
        if not isinstance(relation_name, str):
            raise TypeError('Relation count field must be a model field name')

        relation = model._meta.get_field(relation_name)
        if relation.many_to_many:
            if relation.auto_created:
                field = relation.field
                source_name = field.m2m_reverse_field_name()
                related_name = field.m2m_field_name()
                relation_model = relation.through
            else:
                field = relation
                source_name = field.m2m_field_name()
                related_name = field.m2m_reverse_field_name()
                relation_model = relation.remote_field.through

            source_attname = relation_model._meta.get_field(source_name).attname
            related_name = relation_model._meta.get_field(related_name).name
        elif relation.one_to_many and relation.auto_created:
            field = relation.field
            relation_model = field.model
            source_attname = field.attname
            related_name = None
        else:
            raise TypeError(
                f'{model.__name__}.{relation_name} must be a many-to-many '
                'or reverse one-to-many relation'
            )
        return relation_model, source_attname, related_name, config

    @classmethod
    def attach_relation_counts(cls, queryset):
        count_fields = cls.get_relation_count_fields()
        if not count_fields:
            return queryset

        model = getattr(queryset, 'model', None)
        queryset = list(queryset)
        if not queryset:
            return queryset

        model = model or queryset[0].__class__
        queryset_ids = [obj.pk for obj in queryset]

        for attr_name, count_config in count_fields.items():
            relation_config = cls._get_relation_count_config(model, count_config)
            relation_model, source_attname, related_name, config = relation_config
            filters = dict(config.get('filters', {}))
            excludes = dict(config.get('excludes', {}))
            related_filters = config.get('related_filters', {})
            related_excludes = config.get('related_excludes', {})
            related_prefix = f'{related_name}__' if related_name else ''
            filters.update({
                f'{related_prefix}{name}': value
                for name, value in related_filters.items()
            })
            excludes.update({
                f'{related_prefix}{name}': value
                for name, value in related_excludes.items()
            })

            counts = dict(
                relation_model._default_manager
                .filter(**{f'{source_attname}__in': queryset_ids}, **filters)
                .exclude(**excludes)
                .values(source_attname)
                .annotate(amount=Count('*'))
                .values_list(source_attname, 'amount')
            )
            for obj in queryset:
                setattr(obj, attr_name, counts.get(obj.pk, 0))
        return queryset


class CommonSerializerMixin(
    DynamicFieldsMixin,
    RelatedModelSerializerMixin,
    SomeFieldsMixin,
    DefaultValueFieldsMixin,
    RelationCountMixin,
):
    pass


class CommonModelSerializer(CommonSerializerMixin, serializers.ModelSerializer):
    pass


class CommonBulkSerializerMixin(BulkSerializerMixin, CommonSerializerMixin):
    _save_kwargs = defaultdict(dict)


class CommonBulkModelSerializer(CommonBulkSerializerMixin, serializers.ModelSerializer):
    pass


class ResourceLabelsMixin(serializers.Serializer):
    labels = LabelRelatedField(
        many=True, label=_("Tags"), required=False, allow_null=True, source="res_labels"
    )

    def update(self, instance: 'LabeledMixin', validated_data: dict) -> 'LabeledMixin':
        labels = validated_data.pop("res_labels", None)
        res = super().update(instance, validated_data)
        if labels is not None:
            instance.res_labels = labels
        return res

    def create(self, validated_data: dict) -> 'LabeledMixin':
        labels = validated_data.pop("res_labels", None)
        instance = super().create(validated_data)
        if labels is not None:
            instance.res_labels = labels
        return instance

    @classmethod
    def setup_eager_labels(cls, queryset):
        if not hasattr(queryset, 'model'):
            return queryset

        fields = ['labels', 'labels__label']
        model = queryset.model
        pk_field = model._meta.pk

        if isinstance(pk_field, OneToOneField):
            fields = ['{}__{}'.format(pk_field.name, f) for f in fields]
        return queryset.prefetch_related(*fields)
