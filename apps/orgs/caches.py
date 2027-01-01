import time

from django.db.transaction import on_commit
from redis.exceptions import ResponseError

from accounts.models import Account
from assets.models import Node, Zone, Asset
from common.cache import Cache, IntegerField
from common.utils import get_logger
from common.utils.timezone import local_zero_hour, local_monday
from orgs.models import Organization
from orgs.tasks import refresh_org_cache_task
from orgs.utils import current_org, tmp_to_org
from perms.models import AssetPermission
from terminal.models import Session
from users.models import UserGroup, User

logger = get_logger(__file__)


class OrgRelatedCache(Cache):

    def __init__(self):
        super().__init__()
        self.current_org = Organization.get_instance(current_org.id)

    def get_current_org(self):
        """
        暴露给子类控制组织的回调
        1. 在交互式环境下能控制组织
        2. 在 celery 任务下能控制组织
        """
        return self.current_org

    def compute_values(self, *fields):
        with tmp_to_org(self.get_current_org()):
            return super().compute_values(*fields)

    def refresh_async(self, *fields):
        """
        在事务提交之后再发送信号，防止因事务的隔离性导致未获得最新的数据
        """

        def func():
            logger.debug(f'CACHE: Send refresh task {self}.{fields}')
            refresh_org_cache_task.delay(str(self.org.id), *fields)

        on_commit(func)

    def expire(self, *fields):
        def func():
            super(OrgRelatedCache, self).expire(*fields)

        on_commit(func)


DATE_CACHE_TTL = 60 * 60 * 48


class OrgResourceStatisticsCache(OrgRelatedCache):
    users_amount = IntegerField()
    assets_amount = IntegerField()
    new_users_amount_this_week = IntegerField()
    new_assets_amount_this_week = IntegerField()
    nodes_amount = IntegerField(queryset=Node.objects)
    zones_amount = IntegerField(queryset=Zone.objects)
    groups_amount = IntegerField(queryset=UserGroup.objects)
    accounts_amount = IntegerField(queryset=Account.objects)
    asset_perms_amount = IntegerField(queryset=AssetPermission.objects)
    total_count_online_users = IntegerField()
    total_count_online_sessions = IntegerField()
    total_count_today_active_assets = IntegerField()
    total_count_today_failed_sessions = IntegerField()

    def __init__(self, org):
        super().__init__()
        self.org = org
        self._pinned_suffix: str | None = None
        self._pinned_version: int | None = None

    def _version_key(self) -> str:
        return f'{self.key_prefix}.org_{self.org.id}.version'

    def _keys_index(self) -> str:
        return f'{self.key_prefix}.org_{self.org.id}.keyset'

    def _current_version(self) -> int:
        value = self.redis.get(self._version_key())
        if value is None:
            return 0
        if isinstance(value, bytes):
            value = value.decode()
        if isinstance(value, str):
            return int(value)
        return 0

    def _decode_index_member(self, value: bytes | str) -> str:
        if isinstance(value, bytes):
            return value.decode()
        return value

    def _prune_index(self) -> None:
        self.redis.zremrangebyscore(self._keys_index(), '-inf', time.time())

    def _read_index(self) -> list[str]:
        try:
            self._prune_index()
            members = self.redis.zrange(self._keys_index(), 0, -1)
        except ResponseError:
            self.redis.delete(self._keys_index())
            return []
        if not isinstance(members, list):
            return []
        live = []
        for raw in members:
            key = self._decode_index_member(raw)
            if self.redis.exists(key):
                live.append(key)
            else:
                self.redis.zrem(self._keys_index(), key)
        return live

    def _known_keys(self) -> list[str]:
        keys = self._read_index()
        keys.append(self.key)
        keys.append(f'{self.key_prefix}.org_{self.org.id}')
        # Preserve order while dropping duplicates.
        return list(dict.fromkeys(keys))

    def _unpin_key(self) -> None:
        self._pinned_suffix = None
        self._pinned_version = None

    def get_key_suffix(self) -> str:
        # Pin version and date bounds for one rebuild so lock, write, reread,
        # and TTL all use the same Redis key.
        if self._pinned_suffix is None:
            today_start = int(local_zero_hour().timestamp())
            week_start = int(local_monday().timestamp())
            self._pinned_version = self._current_version()
            self._pinned_suffix = (
                f'org_{self.org.id}:v{self._pinned_version}:{today_start}:{week_start}'
            )
        return self._pinned_suffix

    @property
    def key(self) -> str:
        return f'{self.key_prefix}.{self.get_key_suffix()}'

    def _store_local_data(self, data: dict) -> None:
        internal = {}
        for field, value in data.items():
            name = field.decode() if isinstance(field, bytes) else field
            if name in self:
                internal[name] = self[name].to_internal_value(value)
        self._data = internal

    def save_data_to_db(self, data: dict) -> None:
        key = self.key
        pinned_version = self._pinned_version
        if pinned_version is not None and self._current_version() != pinned_version:
            # The organization version moved during this rebuild. Keep the
            # computed values for the current request, but do not write the
            # stale result into the new version.
            self._store_local_data(data)
            return

        expire_at = time.time() + DATE_CACHE_TTL
        pipe = self.redis.pipeline(transaction=True)
        pipe.hset(key, mapping=data)
        pipe.expire(key, DATE_CACHE_TTL)
        # ZADD is atomic, so concurrent timezone rebuilds cannot drop each
        # other's keys. Scores are hash expiry times so stale names can be
        # removed without scanning Redis.
        pipe.zadd(self._keys_index(), {key: expire_at})
        pipe.zremrangebyscore(self._keys_index(), '-inf', time.time())
        pipe.expire(self._keys_index(), DATE_CACHE_TTL)
        pipe.execute()
        loaded = self.load_data_from_db()
        if not loaded:
            self._store_local_data(data)

    def expire(self, *fields: str) -> None:
        def func() -> None:
            self._data = None
            if not fields:
                # Full invalidation: bump the organization version so every
                # timezone/date variant becomes unreachable without SCAN.
                self._unpin_key()
                self.redis.incr(self._version_key())
                self.redis.delete(f'{self.key_prefix}.org_{self.org.id}')
                return

            # Session and other partial invalidations drop only the named
            # fields from known hashes. Unrelated totals stay cached.
            for key in self._known_keys():
                if self.redis.exists(key):
                    self.redis.hdel(key, *fields)

        on_commit(func)

    def get_current_org(self):
        return self.org

    def get_users(self):
        return User.get_org_users(self.org)

    @staticmethod
    def get_assets():
        return Asset.objects.all()

    def compute_users_amount(self):
        users = self.get_users()
        return users.count()

    def compute_new_users_amount_this_week(self):
        monday_time = local_monday()
        users = self.get_users().filter(date_joined__gte=monday_time)
        return users.count()

    def compute_assets_amount(self):
        assets = self.get_assets()
        return assets.count()

    def compute_new_assets_amount_this_week(self):
        monday_time = local_monday()
        assets = self.get_assets().filter(date_created__gte=monday_time)
        return assets.count()

    @staticmethod
    def compute_total_count_online_users():
        return Session.objects.filter(
            is_finished=False
        ).values_list('user_id').distinct().count()

    @staticmethod
    def compute_total_count_online_sessions():
        return Session.objects.filter(is_finished=False).count()

    @staticmethod
    def compute_total_count_today_active_assets():
        t = local_zero_hour()
        return Session.objects.filter(date_start__gte=t).values('asset_id').distinct().count()

    @staticmethod
    def compute_total_count_today_failed_sessions():
        t = local_zero_hour()
        return Session.objects.filter(date_start__gte=t, is_success=False).count()
