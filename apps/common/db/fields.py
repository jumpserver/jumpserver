# -*- coding: utf-8 -*-
#

import ipaddress
import json
import logging
import operator
import re
from typing import Any, Protocol

from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.validators import MinValueValidator, MaxValueValidator
from django.db import models
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import Q, Manager, QuerySet, lookups
from django.db.models.fields.json import CaseInsensitiveMixin
from django.utils.translation import gettext, gettext_lazy as _
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.utils.encoders import JSONEncoder

from common.utils import contains_ip
from .utils import Encryptor
from .validators import PortRangeValidator

__all__ = [
    "CaseSensitiveCharField",
    "UnicodeCharField",
    "UnicodeTextField",
    "JsonMixin",
    "JsonDictMixin",
    "JsonListMixin",
    "JsonTypeMixin",
    "JsonCharField",
    "JsonTextField",
    "JsonListCharField",
    "JsonListTextField",
    "JsonDictCharField",
    "JsonDictTextField",
    "EncryptCharField",
    "EncryptTextField",
    "EncryptMixin",
    "EncryptJsonDictTextField",
    "EncryptJsonDictCharField",
    "PortField",
    "PortRangeField",
    "BitChoices",
    "TreeChoices",
    "JSONManyToManyField",
    "RelatedManager",
]


class _UnicodeFieldMixin:
    """Use full Unicode on MySQL, leaving other backends' defaults intact."""

    def db_parameters(self, connection):
        params = super().db_parameters(connection)
        if connection.vendor == 'mysql' and params.get('collation') is None:
            params['collation'] = 'utf8mb4_general_ci'
        return params


class UnicodeCharField(_UnicodeFieldMixin, models.CharField):
    pass


class UnicodeTextField(_UnicodeFieldMixin, models.TextField):
    pass


class CaseSensitiveCharField(models.CharField):
    """Keep exact identity lookups and unique indexes case-sensitive on MySQL."""

    def db_parameters(self, connection: BaseDatabaseWrapper) -> dict[str, str | None]:
        params = super().db_parameters(connection)
        if connection.vendor == 'mysql' and params.get('collation') is None:
            params['collation'] = 'utf8mb4_bin'
        return params


# MySQL LIKE follows the column collation. Django handles the same binary
# collation for JSON strings by lowering both sides of explicit i-lookups.
@CaseSensitiveCharField.register_lookup
class _IExact(CaseInsensitiveMixin, lookups.IExact):
    pass


@CaseSensitiveCharField.register_lookup
class _IContains(CaseInsensitiveMixin, lookups.IContains):
    pass


@CaseSensitiveCharField.register_lookup
class _IStartsWith(CaseInsensitiveMixin, lookups.IStartsWith):
    pass


@CaseSensitiveCharField.register_lookup
class _IEndsWith(CaseInsensitiveMixin, lookups.IEndsWith):
    pass


class JsonMixin:
    tp = None

    @staticmethod
    def json_decode(data):
        try:
            return json.loads(data)
        except (TypeError, json.JSONDecodeError):
            return None

    @staticmethod
    def json_encode(data):
        return json.dumps(data, cls=JSONEncoder)

    def from_db_value(self, value, expression, connection, context=None):
        if value is None:
            return value
        return self.json_decode(value)

    def to_python(self, value):
        if value is None:
            return value

        if not isinstance(value, str) or not value.startswith('"'):
            return value
        else:
            return self.json_decode(value)

    def get_prep_value(self, value):
        if value is None:
            return value
        return self.json_encode(value)


class JsonTypeMixin(JsonMixin):
    tp = dict

    def from_db_value(self, value, expression, connection, context=None):
        value = super().from_db_value(value, expression, connection, context)
        if not isinstance(value, self.tp):
            value = self.tp()
        return value

    def to_python(self, value):
        data = super().to_python(value)
        if not isinstance(data, self.tp):
            data = self.tp()
        return data

    def get_prep_value(self, value):
        if not isinstance(value, self.tp):
            value = self.tp()
        return self.json_encode(value)


class JsonDictMixin(JsonTypeMixin):
    tp = dict


class JsonDictCharField(JsonDictMixin, models.CharField):
    description = _("Marshal dict data to char field")


class JsonDictTextField(JsonDictMixin, models.TextField):
    description = _("Marshal dict data to text field")


class JsonListMixin(JsonTypeMixin):
    tp = list


class JsonStrListMixin(JsonListMixin):
    pass


class JsonListCharField(JsonListMixin, models.CharField):
    description = _("Marshal list data to char field")


class JsonListTextField(JsonListMixin, models.TextField):
    description = _("Marshal list data to text field")


class JsonCharField(JsonMixin, models.CharField):
    description = _("Marshal data to char field")


class JsonTextField(JsonMixin, models.TextField):
    description = _("Marshal data to text field")


class EncryptMixin:
    """
    EncryptMixin要放在最前面
    """

    def from_db_value(self, value, expression, connection, context=None):
        if value is None:
            return value

        encryptor = Encryptor(value)
        plain_value = encryptor.decrypt()

        # 可能和Json mix，所以要先解密，再json
        sp = super()
        if hasattr(sp, "from_db_value"):
            plain_value = sp.from_db_value(plain_value, expression, connection, context)
        return plain_value

    def get_prep_value(self, value):
        if value is None:
            return value

        # 先 json 再解密
        sp = super()
        if hasattr(sp, "get_prep_value"):
            value = sp.get_prep_value(value)

        # 替换新的加密方式
        return Encryptor(value).encrypt()


class EncryptTextField(EncryptMixin, models.TextField):
    description = _("Encrypt field using Secret Key")


class EncryptCharField(EncryptMixin, models.CharField):
    """Optionally keep plaintext validation separate from ciphertext storage."""

    @staticmethod
    def change_max_length(kwargs):
        kwargs.setdefault("max_length", 1024)
        max_length = kwargs.get("max_length")
        if max_length < 129:
            max_length = 128
        max_length = max_length * 2
        kwargs["max_length"] = max_length

    def __init__(self, *args, storage_max_length=None, **kwargs):
        self.storage_max_length = storage_max_length
        if storage_max_length is None:
            self.change_max_length(kwargs)
        super().__init__(*args, **kwargs)

    def db_type_parameters(self, connection):
        params = super().db_type_parameters(connection)
        if self.storage_max_length is not None:
            params['max_length'] = self.storage_max_length
        return params

    def db_parameters(self, connection):
        params = super().db_parameters(connection)
        if (
            self.storage_max_length is not None
            and connection.vendor == 'mysql'
            and params['collation'] is None
        ):
            # Ciphertext is base64 ASCII; avoid an oversized utf8mb4 unique index.
            params['collation'] = 'ascii_bin'
        return params

    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()
        if self.storage_max_length is not None:
            kwargs['storage_max_length'] = self.storage_max_length
            return name, path, args, kwargs
        max_length = kwargs.pop("max_length")
        if max_length > 255:
            max_length = max_length // 2
        kwargs["max_length"] = max_length
        return name, path, args, kwargs


class EncryptJsonDictTextField(EncryptMixin, JsonDictTextField):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)


class EncryptJsonDictCharField(EncryptMixin, JsonDictCharField):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)


class PortField(models.IntegerField):
    def __init__(self, *args, **kwargs):
        kwargs.update(
            {
                "blank": False,
                "null": False,
                "validators": [MinValueValidator(0), MaxValueValidator(65535)],
            }
        )
        super().__init__(*args, **kwargs)


class TreeChoices(models.Choices):
    @classmethod
    def is_tree(cls):
        return True

    @classmethod
    def branches(cls):
        return [i for i in cls]

    @classmethod
    def tree(cls):
        if not cls.is_tree():
            return []
        root = [_("All"), cls.branches()]
        return [cls.render_node(root)]

    @classmethod
    def render_node(cls, node):
        if isinstance(node, models.Choices):
            return {
                "value": node.name,
                "label": node.label,
            }
        else:
            name, children = node
            return {
                "value": name,
                "label": name,
                "children": [cls.render_node(child) for child in children],
            }

    @classmethod
    def all(cls):
        return [i[0] for i in cls.choices]


class BitChoices(models.IntegerChoices, TreeChoices):
    @classmethod
    def is_tree(cls):
        return False

    @classmethod
    def all(cls):
        # 权限 12 位 最大值
        return 4095


class PortRangeField(models.CharField):
    def __init__(self, **kwargs):
        kwargs['max_length'] = 16
        super().__init__(**kwargs)
        self.validators.append(PortRangeValidator())


class RelatedManager:
    _allowed_filter_attrs = {
        'users.user': frozenset({
            'name', 'username', 'email', 'comment', 'is_active', 'is_first_login',
            'system_roles', 'org_roles', 'groups', 'labels',
        }),
        'assets.asset': frozenset({
            'name', 'address', 'nodes', 'platform', 'category', 'type',
            'protocols', 'labels', 'comment',
        }),
        'accounts.account': frozenset({'name', 'asset'}),
    }
    _user_email_matchers = {
        'exact': operator.eq,
        'startswith': str.startswith,
        'contains': operator.contains,
    }

    def __init__(self, instance, field):
        self.instance = instance
        self.field = field
        self.value = None

    def set(self, value):
        self.value = value
        self.instance.__dict__[self.field.name] = value

    @classmethod
    def get_to_filter_qs(
        cls, value: object, to_model: type[models.Model], *, queryset: QuerySet | None = None,
    ) -> list[Q]:
        """
        这个是 instance 去查找 to_model 的 queryset 的 Q
        :param value:
        :param to_model:
        :return:
        """
        default = [Q()]
        if not value or not isinstance(value, dict):
            return default

        if value["type"] == "all":
            return default
        elif value["type"] == "ids" and isinstance(value.get("ids"), list):
            return [Q(id__in=value["ids"])]
        elif value["type"] == "attrs":
            return cls._get_filter_attrs_qs(value, to_model, queryset=queryset)
        else:
            return default

    @classmethod
    def filter_queryset_by_model(cls, value, to_model):
        if hasattr(to_model, "get_queryset"):
            queryset = to_model.get_queryset()
        else:
            queryset = to_model.objects.all()
        return cls.filter_queryset(value, queryset)

    @classmethod
    def filter_queryset(cls, value, queryset):
        for q in cls.get_to_filter_qs(value, queryset.model, queryset=queryset):
            queryset = queryset.filter(q)
        return queryset.distinct()

    @staticmethod
    def get_ip_in_q(name, val):
        q = Q()
        if isinstance(val, str):
            val = [val]
        if '*' in val:
            return Q()
        for ip in val:
            if not ip:
                continue
            try:
                if '/' in ip:
                    network = ipaddress.ip_network(ip)
                    ips = network.hosts()
                    q |= Q(**{"{}__in".format(name): ips})
                elif '-' in ip:
                    start_ip, end_ip = ip.split('-')
                    start_ip = ipaddress.ip_address(start_ip)
                    end_ip = ipaddress.ip_address(end_ip)
                    q |= Q(**{"{}__range".format(name): (start_ip, end_ip)})
                elif len(ip.split('.')) == 4:
                    q |= Q(**{"{}__exact".format(name): ip})
                else:
                    q |= Q(**{"{}__startswith".format(name): ip})
            except ValueError:
                continue
        return q

    @classmethod
    def get_validated_attr_rules(
        cls, to_model: type[models.Model], attr_rules: object,
    ) -> list[tuple[str, Any, str]]:
        # Asset subclasses use the same public attributes as Asset.
        for model in (to_model, *to_model._meta.get_parent_list()):
            allowed_attrs = cls._allowed_filter_attrs.get(model._meta.label_lower)
            if allowed_attrs is not None:
                break
        else:
            raise DRFValidationError({'attr_rules': gettext('Unsupported filter model.')})

        if not isinstance(attr_rules, list) or not attr_rules:
            raise DRFValidationError({'attr_rules': gettext('Invalid attribute rule.')})

        rules = []
        for attr in attr_rules:
            if not isinstance(attr, dict):
                raise DRFValidationError({'attr_rules': gettext('Invalid attribute rule.')})

            name = attr.get('name')
            val = attr.get('value')
            match = attr.get('match', 'exact')
            if not isinstance(name, str) or '__' in name or name not in allowed_attrs:
                raise DRFValidationError({'attr_rules': gettext('Invalid filter attribute.')})
            if val is None or not isinstance(match, str):
                raise DRFValidationError({'attr_rules': gettext('Invalid attribute rule.')})
            rules.append((name, val, match))
        return rules

    @classmethod
    def _get_filter_attrs_qs(
        cls, value: dict[str, object] | None, to_model: type[models.Model], *, queryset: QuerySet | None = None,
    ) -> list[Q]:
        rules = cls.get_validated_attr_rules(to_model, (value or {}).get('attrs'))
        filters = []
        email_rules = []
        match_user_email = queryset is not None and to_model._meta.label_lower == 'users.user'
        # 特殊情况有这几种，
        # 1. 像 资产中的 type 和 category，集成自 Platform。所以不能直接查询
        # 2. 像 资产中的 nodes，不是简单的 m2m，是树 的关系
        # 3. 像 用户中的 orgs 也不是简单的 m2m，也是计算出来的
        # get_filter_{}_attr_q 处理复杂的
        custom_attr_filter = getattr(to_model, "get_json_filter_attr_q", None)
        for name, val, match in rules:
            if match_user_email and name == 'email' and match in cls._user_email_matchers:
                if not isinstance(val, str):
                    raise DRFValidationError({'attr_rules': gettext('Invalid attribute rule.')})
                if match != 'exact' or val != '*':
                    email_rules.append((cls._user_email_matchers[match], val))
                continue

            custom_filter_q = None
            spec_attr_filter = getattr(to_model, "get_{}_filter_attr_q".format(name), None)
            if spec_attr_filter:
                custom_filter_q = spec_attr_filter(val, match)
            elif custom_attr_filter:
                custom_filter_q = custom_attr_filter(name, val, match)
            if custom_filter_q:
                filters.append(custom_filter_q)
                continue

            if match == 'ip_in':
                q = cls.get_ip_in_q(name, val)
            elif match in ("contains", "startswith", "endswith", "gte", "lte", "gt", "lt"):
                lookup = "{}__{}".format(name, match)
                q = Q(**{lookup: val})
            elif match == 'regex':
                try:
                    re.compile(val)
                    lookup = "{}__{}".format(name, match)
                    q = Q(**{lookup: val})
                except re.error:
                    q = Q(pk__isnull=True)
            elif match == "not":
                q = ~Q(**{name: val})
            elif match.startswith('m2m'):
                if not isinstance(val, list):
                    val = [val]
                if match == 'm2m_all':
                    for v in val:
                        filters.append(Q(**{"{}__in".format(name): [v]}))
                    continue
                else:
                    q = Q(**{"{}__in".format(name): val})
            elif match == 'in':
                if not isinstance(val, list):
                    val = [val]
                q = Q() if '*' in val else Q(**{"{}__in".format(name): val})
            else:
                q = Q() if val == '*' else Q(**{name: val})
            filters.append(q)

        if email_rules:
            for q in filters:
                queryset = queryset.filter(q)
            filters.append(cls._get_user_email_filter_q(queryset, email_rules))
        return filters

    @staticmethod
    def _get_user_email_filter_q(queryset, email_rules):
        # Django decrypts email on read. Scan only the users left by the other filters.
        candidates = queryset.order_by().values_list('pk', 'email').distinct().iterator()
        return Q(pk__in=[
            pk for pk, email in candidates
            if all(matches(email or '', value) for matches, value in email_rules)
        ])

    def _get_queryset(self):
        to_model = apps.get_model(self.field.to)
        value = self.value
        return self.filter_queryset_by_model(value, to_model)

    def get_attr_q(self):
        to_model = apps.get_model(self.field.to)
        qs = self._get_filter_attrs_qs(self.value, to_model)
        return qs

    def all(self):
        return self._get_queryset()

    def filter(self, *args, **kwargs):
        queryset = self._get_queryset()
        return queryset.filter(*args, **kwargs)


class _RelatedObject(Protocol):
    @property
    def id(self) -> object: ...


class JSONManyToManyDescriptor:
    def __init__(self, field):
        self.field = field
        self._is_setting = False

    def __get__(self, instance, owner=None):
        if instance is None:
            return self

        if not hasattr(instance, "_related_manager_cache"):
            instance._related_manager_cache = {}
        if self.field.name not in instance._related_manager_cache:
            manager = RelatedManager(instance, self.field)
            instance._related_manager_cache[self.field.name] = manager
        manager = instance._related_manager_cache[self.field.name]
        return manager

    def __set__(self, instance, value):
        if instance is None:
            return

        if not hasattr(instance, "_related_manager_cache"):
            instance._related_manager_cache = {}

        if self.field.name not in instance._related_manager_cache:
            manager = self.__get__(instance, instance.__class__)
        else:
            manager = instance._related_manager_cache[self.field.name]

        if isinstance(value, RelatedManager):
            value = value.value
        manager.set(value)

    def is_match(self, obj: _RelatedObject, attr_rules: list[dict[str, Any]]) -> bool:
        # m2m 的情况
        # 自定义的情况：比如 nodes, category
        res = True
        to_model = apps.get_model(self.field.to)
        # Reject invalid stored rules before any lookup. A non-match could skip a deny rule.
        rules = RelatedManager.get_validated_attr_rules(to_model, attr_rules)
        custom_attr_filter = getattr(to_model, "get_json_filter_attr_q", None)

        custom_q = Q()
        for name, rule_value, rule_match in rules:
            value = getattr(obj, name, None)
            if value is None:
                value = ''

            custom_filter_q = None
            spec_attr_filter = getattr(to_model, "get_{}_filter_attr_q".format(name), None)
            if spec_attr_filter:
                custom_filter_q = spec_attr_filter(rule_value, rule_match)
            elif custom_attr_filter:
                custom_filter_q = custom_attr_filter(name, rule_value, rule_match)
            if custom_filter_q:
                custom_q &= custom_filter_q
                continue

            match rule_match:
                case 'in':
                    res &= value in rule_value or '*' in rule_value
                case 'exact':
                    res &= value == rule_value or rule_value == '*'
                case 'contains':
                    res &= rule_value in value
                case 'startswith':
                    res &= str(value).startswith(str(rule_value))
                case 'endswith':
                    res &= str(value).endswith(str(rule_value))
                case 'regex':
                    try:
                        matched = bool(re.search(r'{}'.format(rule_value), value))
                    except Exception as e:
                        logging.error('Error regex match: %s', e)
                        matched = False
                    res &= matched
                case 'not':
                    res &= value != rule_value
                case 'gte' | 'lte' | 'gt' | 'lt':
                    operations = {
                        'gte': lambda x, y: x >= y,
                        'lte': lambda x, y: x <= y,
                        'gt': lambda x, y: x > y,
                        'lt': lambda x, y: x < y
                    }
                    res &= operations[rule_match](value, rule_value)
                case 'ip_in':
                    if isinstance(rule_value, str):
                        rule_value = [rule_value]
                    res &= '*' in rule_value or contains_ip(value, rule_value)
                case rule_match if rule_match.startswith('m2m'):
                    if isinstance(value, Manager):
                        value = value.values_list('id', flat=True)
                    elif isinstance(value, QuerySet):
                        value = value.values_list('id', flat=True)
                    elif isinstance(value, models.Model):
                        value = [value.id]
                    if isinstance(rule_value, (str, int)):
                        rule_value = [rule_value]
                    value = set(map(str, value))
                    rule_value = set(map(str, rule_value))

                    if rule_match == 'm2m_all':
                        res &= rule_value.issubset(value)
                    else:
                        res &= bool(value & rule_value)
                case __:
                    logging.error("unknown match: {}".format(rule_match))
                    res &= False

            if not res:
                return res

        if custom_q:
            res &= to_model.objects.filter(custom_q).filter(id=obj.id).exists()
        return res

    def get_filter_q(self, instance):
        """
        这个是某个 instance 获取 关联 资源的 filter q
        :param instance:
        :return:
        """
        model_cls = self.field.model
        field_name = self.field.column
        q = Q(**{f'{field_name}__type': 'all'}) | \
            Q(**{
                f'{field_name}__type': 'ids',
                f'{field_name}__ids__contains': [str(instance.id)]
            })
        queryset_id_attrs = model_cls.objects \
            .filter(**{'{}__type'.format(field_name): 'attrs'}) \
            .values_list('id', '{}__attrs'.format(field_name))
        ids = [str(_id) for _id, attr_rules in queryset_id_attrs
               if self.is_match(instance, attr_rules)]
        if ids:
            q |= Q(id__in=ids)
        return q


class JSONManyToManyField(models.JSONField):
    def __init__(self, to, *args, allow_empty_ids=False, **kwargs):
        self.to = to
        self.allow_empty_ids = allow_empty_ids
        super().__init__(*args, **kwargs)

    def contribute_to_class(self, cls, name, **kwargs):
        super().contribute_to_class(cls, name, **kwargs)
        setattr(cls, self.name, JSONManyToManyDescriptor(self))

    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()
        kwargs['to'] = self.to
        if self.allow_empty_ids:
            kwargs['allow_empty_ids'] = True
        return name, path, args, kwargs

    @staticmethod
    def check_value(val, allow_empty_ids=False):
        if not val:
            return val
        e = ValueError(_(
            "Invalid JSON data for JSONManyToManyField, should be like "
            "{'type': 'all'} or {'type': 'ids', 'ids': []} "
            "or {'type': 'attrs', 'attrs': [{'name': 'ip', 'match': 'exact', 'value': '1.1.1.1'}}"
        ))
        if not isinstance(val, dict):
            raise e
        if val["type"] not in ["all", "ids", "attrs"]:
            raise ValueError(_('Invalid type, should be "all", "ids" or "attrs"'))
        if val["type"] == "ids":
            if not isinstance(val["ids"], list):
                raise ValueError(_("Invalid ids for ids, should be a list"))
            if not val["ids"] and not allow_empty_ids:
                raise ValueError(_("This field is required."))
        elif val["type"] == "attrs":
            if not isinstance(val["attrs"], list):
                raise ValueError(_("Invalid attrs, should be a list of dict"))
            if not val["attrs"]:
                raise ValueError(_("This field is required."))
            for attr in val["attrs"]:
                if not isinstance(attr, dict):
                    raise ValueError(_("Invalid attrs, should be a list of dict"))
                if 'name' not in attr or 'value' not in attr:
                    raise ValueError(_("Invalid attrs, should be has name and value"))

    def get_prep_value(self, value):
        if value is None:
            return None
        if isinstance(value, RelatedManager):
            value = value.value
        return value

    def validate(self, value, model_instance):
        super().validate(value, model_instance)
        if not isinstance(value, dict):
            raise ValidationError(gettext("Invalid JSON data for JSONManyToManyField."))
        self.check_value(value, self.allow_empty_ids)
