import json
from datetime import datetime
from uuid import UUID

from django.core.cache import cache
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from common.utils import get_request_ip, get_logger
from common.utils.encode import Singleton
from common.utils.timezone import as_current_tz
from jumpserver.utils import current_request
from orgs.models import Organization
from orgs.utils import get_current_org_id
from settings.models import Setting
from users.models import Preference
from .backends import get_operate_log_storage
from .const import ActorTypeChoices
from .redaction import mask_sensitive_value

logger = get_logger(__name__)


class OperatorLogHandler(metaclass=Singleton):
    CACHE_KEY = 'OPERATOR_LOG_CACHE_KEY'
    SYSTEM_OBJECTS = frozenset({"Role"})
    PREFER_CURRENT_ELSE_USER = frozenset({"SSOToken"})

    def __init__(self):
        self.log_client = self.get_storage_client()

    @staticmethod
    def get_storage_client():
        client = get_operate_log_storage()
        return client

    @staticmethod
    def _consistent_type_to_str(value1, value2):
        if isinstance(value1, datetime):
            value1 = as_current_tz(value1).strftime('%Y-%m-%d %H:%M:%S')
        if isinstance(value2, datetime):
            value2 = as_current_tz(value2).strftime('%Y-%m-%d %H:%M:%S')
        return value1, value2

    @classmethod
    def _normalize_diff_value(cls, value):
        if isinstance(value, datetime):
            return as_current_tz(value).strftime('%Y-%m-%d %H:%M:%S')
        if isinstance(value, UUID):
            return str(value)
        if isinstance(value, dict):
            return {k: cls._normalize_diff_value(v) for k, v in value.items()}
        if isinstance(value, (list, tuple, set)):
            return [cls._normalize_diff_value(v) for v in value]
        return value

    @classmethod
    def _value_equal_for_diff(cls, left, right):
        left = cls._normalize_diff_value(left)
        right = cls._normalize_diff_value(right)
        if left == right:
            return True

        return str(left) == str(right)

    def _look_for_two_dict_change(self, left_dict, right_dict):
        before, after = {}, {}
        for key in left_dict.keys() | right_dict.keys():
            pre_value = left_dict.get(key, '')
            value = right_dict.get(key, '')
            if self._value_equal_for_diff(pre_value, value):
                continue
            before[key] = pre_value
            after[key] = value
        return before, after

    def cache_instance_before_data(self, instance_dict):
        instance_id = instance_dict.get('id')
        if instance_id is None:
            return

        key = '%s_%s' % (self.CACHE_KEY, instance_id)
        cache.set(key, instance_dict, 3)

    def get_instance_dict_from_cache(self, instance_id):
        if instance_id is None:
            return None, None

        key = '%s_%s' % (self.CACHE_KEY, instance_id)
        cache_instance = cache.get(key, {})
        log_id = cache_instance.get('operate_log_id')
        return log_id, cache_instance

    def get_instance_current_with_cache_diff(self, current_instance):
        log_id, before, after = None, None, None
        instance_id = current_instance.get('id')
        if instance_id is None:
            return log_id, before, after

        try:
            log_id, cache_instance = self.get_instance_dict_from_cache(instance_id)
        except Exception as err:
            logger.error('Get instance diff from cache error: %s' % err)
            return log_id, before, after

        if not cache_instance:
            return log_id, before, after

        before, after = self._look_for_two_dict_change(
            cache_instance, current_instance
        )
        return log_id, before, after

    @staticmethod
    def get_resource_display(resource: object) -> str:
        if isinstance(resource, Setting):
            from settings.serializers import SettingsSerializer
            return SettingsSerializer().get_field_label(resource.name)
        if isinstance(resource, Preference):
            from users.serializers import PreferenceSerializer
            return PreferenceSerializer().get_field_label(resource.name)
        return str(resource)

    @staticmethod
    def serialized_value(value: (list, tuple)):
        if len(value) == 0:
            return ''
        if all(isinstance(item, str) for item in value):
            return ','.join(value)
        return json.dumps(value)

    def __data_processing(self, dict_item):
        new_data = {}
        for label, item in dict_item.items():
            if not isinstance(item, (dict,)):
                continue
            value = mask_sensitive_value(item.get('value', ''), item.get('name', ''))
            if isinstance(value, bool):
                value = _('Yes') if value else _('No')
            elif isinstance(value, (list, tuple)):
                value = self.serialized_value(value)
            new_data[label] = value
        return new_data

    def data_processing(self, before, after):
        if before:
            before = self.__data_processing(before)
        if after:
            after = self.__data_processing(after)
        return before, after

    def get_org_id(self, user, object_name):
        if object_name in self.SYSTEM_OBJECTS:
            return Organization.SYSTEM_ID

        current = get_current_org_id()
        current_id = str(current) if current else None

        if object_name in self.PREFER_CURRENT_ELSE_USER:
            if current_id and current_id != Organization.DEFAULT_ID:
                return current_id

            org = user.orgs.distinct().first()
            return str(org.id) if org else Organization.DEFAULT_ID

        return current_id or Organization.DEFAULT_ID

    @staticmethod
    def format_operator_name(user) -> str:
        # OperateLog.user is CharField(128). Components register with name == username,
        # so using username avoids overflowing 128 chars on 64-char component names.
        if getattr(user, 'is_service_account', False) is True:
            username = getattr(user, 'username', None)
            if isinstance(username, str) and username:
                return username[:128]
        return str(user)[:128]

    def create_or_update_operate_log(
            self, action, resource_type, resource=None, resource_display=None,
            force=False, log_id=None, before=None, after=None,
            object_name=None, user=None, org_id=None, remote_addr=None,
            resource_id=None, actor_type=None,
    ):
        request = current_request if current_request else None
        if user is None:
            user = request.user if request else None
        if not user or not user.is_authenticated:
            return

        if actor_type is None:
            actor_type = (
                ActorTypeChoices.service_account
                if getattr(user, 'is_service_account', False) is True
                else ActorTypeChoices.user
            )

        if remote_addr is None:
            remote_addr = get_request_ip(request) if request else ''
        if resource_display is None:
            resource_display = self.get_resource_display(resource)
        if resource_id is None:
            resource_id = getattr(resource, 'pk', '')
        if not force and (before == after):
            # 前后都没变化，没必要生成日志，除非手动强制保存
            return
        before, after = self.data_processing(before, after)

        if org_id is None:
            org_id = self.get_org_id(user, object_name)
        data = {
            'id': log_id, "user": self.format_operator_name(user),
            'actor_type': actor_type,
            'action': action,
            'resource_type': str(resource_type), 'org_id': org_id,
            'resource_id': resource_id, 'resource': resource_display,
            'remote_addr': remote_addr, 'before': before, 'after': after,
        }
        with transaction.atomic():
            if self.log_client.ping(timeout=1):
                client = self.log_client
            else:
                logger.info('Switch default operate log storage save.')
                client = get_operate_log_storage(default=True)

            try:
                client.save(**data)
            except Exception as e:
                error_msg = 'An error occurred saving OperateLog.' \
                            'Error: %s, Data: %s' % (e, data)
                logger.error(error_msg)


op_handler = OperatorLogHandler()
# 理论上操作日志的唯一入口
create_or_update_operate_log = op_handler.create_or_update_operate_log
cache_instance_before_data = op_handler.cache_instance_before_data
get_instance_current_with_cache_diff = op_handler.get_instance_current_with_cache_diff
get_instance_dict_from_cache = op_handler.get_instance_dict_from_cache
