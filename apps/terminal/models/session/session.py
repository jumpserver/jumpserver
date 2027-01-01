from __future__ import unicode_literals

import os
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import UploadedFile
from django.db import models
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from redis.exceptions import RedisError

from accounts.models import Account
from assets.models import Asset
from common.utils import get_object_or_none, lazyproperty
from common.utils.lock import AcquireFailed, DistributedLock
from orgs.mixins.models import OrgModelMixin
from terminal.const import SessionType, TerminalType, LoginFrom
from users.models import User


class Session(OrgModelMixin):
    if TYPE_CHECKING:
        get_login_from_display: Callable[[], str]
        terminal_id: uuid.UUID | None

    id = models.UUIDField(default=uuid.uuid4, primary_key=True)
    user = models.CharField(max_length=128, verbose_name=_("User"), db_index=True)
    user_id = models.CharField(blank=True, default='', max_length=36, db_index=True)
    asset = models.CharField(max_length=128, verbose_name=_("Asset"), db_index=True)
    asset_id = models.CharField(blank=True, default='', max_length=36, db_index=True)
    account = models.CharField(max_length=128, verbose_name=_("Account"), db_index=True)
    account_id = models.CharField(max_length=128, verbose_name=_("Account ID"), db_index=True)
    protocol = models.CharField(default='ssh', max_length=16, db_index=True)
    login_from = models.CharField(max_length=2, choices=LoginFrom.choices, default="ST", verbose_name=_("Login from"))
    type = models.CharField(max_length=16, default='normal', db_index=True)
    remote_addr = models.CharField(max_length=128, verbose_name=_("Remote addr"), blank=True, null=True)
    is_success = models.BooleanField(default=True, db_index=True)
    is_finished = models.BooleanField(default=False, db_index=True)
    has_replay = models.BooleanField(default=False, verbose_name=_("Replay"))
    has_command = models.BooleanField(default=False, verbose_name=_("Command"))
    terminal = models.ForeignKey('terminal.Terminal', null=True, on_delete=models.DO_NOTHING, db_constraint=False)
    date_start = models.DateTimeField(verbose_name=_("Date start"), db_index=True, default=timezone.now)
    date_end = models.DateTimeField(verbose_name=_("Date end"), null=True)
    comment = models.TextField(blank=True, null=True, verbose_name=_("Comment"))
    cmd_amount = models.IntegerField(default=-1, verbose_name=_("Command amount"))
    error_reason = models.CharField(max_length=128, blank=True, verbose_name=_("Error reason"))
    replay_size = models.BigIntegerField(default=0, verbose_name=_("Replay size"))

    upload_to = 'replay'
    ACTIVE_CACHE_KEY_PREFIX = 'SESSION_ACTIVE_{}'
    LOCK_CACHE_KEY_PREFIX = 'TOGGLE_LOCKED_SESSION_{}'
    SUFFIX_MAP = {2: '.replay.gz', 3: '.cast.gz', 4: '.replay.mp4', 5: '.replay.json'}
    DEFAULT_SUFFIXES = ['.replay.gz', '.cast.gz', '.gz', '.replay.mp4']

    # Todo: 将来干掉 local_path, 使用 default storage 实现
    def get_all_possible_local_path(self):
        """
        获取所有可能的本地存储录像文件路径
        :return:
        """
        return [self.get_local_storage_path_by_suffix(suffix)
                for suffix in self.SUFFIX_MAP.values()]

    def get_all_possible_relative_path(self):
        """
        获取所有可能的外部存储录像文件路径
        :return:
        """
        return [self.get_relative_path_by_suffix(suffix)
                for suffix in self.SUFFIX_MAP.values()]

    def get_local_storage_path_by_suffix(self, suffix='.cast.gz'):
        """
        local_path: replay/2021-12-08/session_id.cast.gz
        通过后缀名获取本地存储的录像文件路径
        :param suffix: .cast.gz | '.replay.gz'
        :return:
        """
        rel_path = self.get_relative_path_by_suffix(suffix)
        return os.path.join(self.upload_to, rel_path)

    def get_relative_path_by_suffix(self, suffix='.cast.gz'):
        """
        relative_path: 2021-12-08/session_id.cast.gz
        通过后缀名获取外部存储录像文件路径
        :param suffix: .cast.gz | '.replay.gz' | '.replay.json'
        :return:
        """
        if suffix == '.replay.json':
            meta_filename = str(self.id) + suffix
            return self.get_replay_part_file_relative_path(meta_filename)
        date = self.date_start.strftime('%Y-%m-%d')
        return os.path.join(date, str(self.id) + suffix)

    def get_local_path_by_relative_path(self, rel_path):
        """
        2021-12-08/session_id.cast.gz
        :param rel_path:
        :return: replay/2021-12-08/session_id.cast.gz
        """
        return '{}/{}'.format(self.upload_to, rel_path)

    def get_relative_path_by_local_path(self, local_path):
        return local_path.replace('{}/'.format(self.upload_to), '')

    def find_ok_relative_path_in_storage(self, storage):
        session_paths = self.get_all_possible_relative_path()
        for rel_path in session_paths:
            # storage 为多个外部存储时, 可能会因部分不可用，
            # 抛出异常, 影响录像的获取
            try:
                if storage.exists(rel_path):
                    return rel_path
            except:
                pass

    @property
    def asset_obj(self):
        return Asset.objects.get(id=self.asset_id)

    @property
    def user_obj(self):
        return User.objects.get(id=self.user_id)

    @property
    def account_obj(self):
        try:
            return get_object_or_none(Account, pk=self.account_id)
        except ValidationError:
            return None

    def can_replay(self):
        return self.has_replay

    @property
    def can_join(self) -> bool:
        if self.is_finished:
            return False
        if self.type != SessionType.normal:
            # 会话监控仅支持 normal，不支持 tunnel 和 command
            return False
        support_types = [TerminalType.lion, TerminalType.koko, TerminalType.razor, TerminalType.nec]
        return getattr(self.terminal, 'type', None) in support_types

    @property
    def can_terminate(self):
        if self.is_finished:
            return False
        else:
            return True

    @property
    def is_locked(self) -> bool:
        if self.is_finished:
            return False
        key = self.LOCK_CACHE_KEY_PREFIX.format(self.id)
        return bool(cache.get(key))

    @classmethod
    def lock_session(cls, session_id):
        key = cls.LOCK_CACHE_KEY_PREFIX.format(session_id)
        # 会话锁定时间为 None，表示永不过期
        # You can set TIMEOUT to None so that, by default, cache keys never expire.
        # https://docs.djangoproject.com/en/4.1/topics/cache/
        cache.set(key, True, timeout=None)

    @classmethod
    def unlock_session(cls, session_id):
        key = cls.LOCK_CACHE_KEY_PREFIX.format(session_id)
        cache.delete(key)

    @lazyproperty
    def terminal_display(self) -> str:
        display = self.terminal.name if self.terminal else ''
        return display

    def get_replay_dir_relative_path(self):
        date = self.date_start.strftime('%Y-%m-%d')
        return os.path.join(date, str(self.id))

    def get_replay_part_file_relative_path(self, filename):
        return os.path.join(self.get_replay_dir_relative_path(), filename)

    def get_replay_part_file_local_storage_path(self, filename):
        return os.path.join(self.upload_to, self.get_replay_part_file_relative_path(filename))

    @staticmethod
    def is_replay_metadata(session_id: str, path: str) -> bool:
        return os.path.basename(path) in (f'{session_id}.replay.json', f'{session_id}.replay.sig')

    @staticmethod
    def replay_metadata_revision(session_id: str) -> str:
        # A new random value on cache eviction also invalidates any in-flight downloads.
        try:
            token = cache.get_or_set(f'replay-revision:{session_id}', lambda: uuid.uuid4().hex, timeout=3600)
        except RedisError as exc:
            raise OSError('Recording metadata revision unavailable') from exc
        if not token:
            raise OSError('Recording metadata revision unavailable')
        return token

    @staticmethod
    def invalidate_replay_metadata(session_id: str) -> None:
        cache.delete(f'replay-revision:{session_id}')

    @staticmethod
    @contextmanager
    def replay_metadata_lock(session_id: str) -> Iterator[None]:
        # Bound the wait, not the lease. A slow backend must not outlive the lock.
        try:
            lock = DistributedLock(f'replay-metadata:{session_id}')
            if not lock.acquire(timeout=5):
                raise AcquireFailed
            try:
                yield
            finally:
                lock.release()
        except (AcquireFailed, RedisError) as exc:
            raise BlockingIOError('Recording metadata is temporarily unavailable') from exc

    @staticmethod
    def _check_replay_replacement(source: str, target: str) -> None:
        from common.storage.replay import SessionPartReplayStorageHandler

        # Either half can arrive first. Do not let a delayed legacy upload
        # discard the signed manifest while its signature is still in flight.
        if not os.path.exists(os.path.splitext(target)[0] + '.sig'):
            try:
                _, existing = SessionPartReplayStorageHandler.read_manifest(target)
            except (FileNotFoundError, ValueError, RecursionError):
                return
            if 'signature_version' not in existing:
                return
        try:
            _, incoming = SessionPartReplayStorageHandler.read_manifest(source)
        except (ValueError, RecursionError) as exc:
            raise OSError('Invalid replacement for signed recording') from exc
        if 'signature_version' not in incoming:
            raise OSError('Cannot replace a signed recording with an unsigned manifest')

    def _publish_local_replay_metadata(self, staged: Path, target: Path, backup: Path) -> None:
        from common.storage.replay import SessionPartReplayStorageHandler as Storage
        from terminal.utils.replay_signature import matches_replay_manifest

        def paired(manifest: Path, signature: Path) -> bool:
            try:
                sig = Storage.read_signature_file(str(signature))
                raw, data = Storage.read_manifest(str(manifest))
            except (FileNotFoundError, ValueError, RecursionError):
                return False
            return data.get('id') == str(self.id) and matches_replay_manifest(str(self.id), raw, sig)

        manifest, signature = staged.with_suffix('.json'), staged.with_suffix('.sig')
        current, sidecar = target.with_suffix('.json'), target.with_suffix('.sig')
        if paired(manifest, signature):
            # Keep the previous pair playable until both replacements arrive.
            # If the second rename fails, restore the old pair and retain both inputs.
            with ExitStack() as rollback:
                if sidecar.exists():
                    sidecar.replace(backup)
                    rollback.callback(backup.replace, sidecar)
                signature.replace(sidecar)
                rollback.callback(sidecar.replace, signature)
                manifest.replace(current)
                rollback.pop_all()
        elif staged == manifest:
            # A first manifest is playable while awaiting its signature.
            if not sidecar.exists() or paired(manifest, sidecar):
                manifest.replace(current)
        elif paired(current, signature):
            signature.replace(sidecar)

    def _save_replay_metadata(self, path: str, local_path: str, upload: UploadedFile) -> None:
        temporary = os.path.join(os.path.dirname(path), f'.upload-{uuid.uuid4().hex}')
        name = default_storage.save(temporary, upload)
        try:
            source, staged = default_storage.path(name), default_storage.path(path)
            target = default_storage.path(local_path)
            with self.replay_metadata_lock(str(self.id)):
                if path.endswith('.replay.json'):
                    self._check_replay_replacement(source, staged)
                    if not settings.SERVER_REPLAY_STORAGE:
                        self._check_replay_replacement(source, target)
                os.replace(source, staged)
                if not settings.SERVER_REPLAY_STORAGE:
                    try:
                        self._publish_local_replay_metadata(Path(staged), Path(target), Path(source))
                    finally:
                        self.invalidate_replay_metadata(str(self.id))
        finally:
            default_storage.delete(name)

    def save_replay_to_storage_with_version(
            self, f: UploadedFile, version: int = 2,
    ) -> tuple[str, None] | tuple[None, OSError]:
        if version <= 4:
            # compatible old API and deprecated in future version
            suffix = self.SUFFIX_MAP.get(version, '.cast.gz')
            rel_path = self.get_relative_path_by_suffix(suffix)
            local_path = self.get_local_storage_path_by_suffix(suffix)
        else:
            # 文件名依赖 上传的文件名，不再使用默认的文件名
            filename = f.name
            rel_path = self.get_replay_part_file_relative_path(filename)
            local_path = self.get_replay_part_file_local_storage_path(filename)
        # Never pair an incoming file with its counterpart from the playback cache.
        metadata = self.is_replay_metadata(str(self.id), rel_path)
        saved_path = local_path
        if metadata:
            saved_path = os.path.join(os.path.dirname(local_path), '.pending', os.path.basename(local_path))
        try:
            if metadata:
                self._save_replay_metadata(saved_path, local_path, f)
            else:
                name = default_storage.save(saved_path, f)
                if name != saved_path:
                    os.replace(default_storage.path(name), default_storage.path(saved_path))
        except OSError as e:
            return None, e

        if settings.SERVER_REPLAY_STORAGE:
            from terminal.tasks import upload_session_replay_file_to_external_storage
            upload_session_replay_file_to_external_storage.delay(str(self.id), saved_path, rel_path)
        return local_path, None

    @classmethod
    def set_sessions_active(cls, session_ids: Iterable[uuid.UUID]) -> None:
        data = {cls.ACTIVE_CACHE_KEY_PREFIX.format(sid): True for sid in session_ids}
        cache.set_many(data, timeout=5 * 60)

    @classmethod
    def get_active_sessions(cls):
        return cls.objects.filter(is_finished=False)

    @classmethod
    def get_session_ids_with_heartbeat(cls, session_ids: Iterable[uuid.UUID]) -> set[uuid.UUID]:
        keys = {cls.ACTIVE_CACHE_KEY_PREFIX.format(pk): pk for pk in session_ids}
        heartbeats = cache.get_many(keys)
        return {pk for key, pk in keys.items() if heartbeats.get(key)}

    def is_active(self):
        key = self.ACTIVE_CACHE_KEY_PREFIX.format(self.id)
        return bool(cache.get(key))

    @property
    def command_amount(self) -> int | None:
        if self.cmd_amount == -1:
            return None if self.is_finished else 0
        return self.cmd_amount

    @property
    def login_from_display(self):
        return self.get_login_from_display()

    def get_asset(self):
        return get_object_or_none(Asset, pk=self.asset_id)

    def get_target_ip(self):
        instance = self.get_asset()
        target_ip = instance.get_target_ip() if instance else ''
        return target_ip

    @property
    def duration(self) -> str:
        date_end = self.date_end or timezone.now()
        delta = date_end - self.date_start
        # 去掉毫秒的显示
        delta = timedelta(seconds=int(delta.total_seconds()))
        return str(delta)

    @classmethod
    def generate_fake(cls, count=100, is_finished=True):
        import random
        from orgs.models import Organization
        from users.models import User
        from assets.models import Asset, SystemUser
        from orgs.utils import get_current_org
        from common.utils.random import random_datetime, random_ip

        org = get_current_org()
        if not org or org.is_root():
            Organization.default().change_to()
        i = 0
        users = User.objects.all()[:100]
        assets = Asset.objects.all()[:100]
        system_users = SystemUser.objects.all()[:100]
        while i < count:
            user_random = random.choices(users, k=10)
            assets_random = random.choices(assets, k=10)
            system_users = random.choices(system_users, k=10)

            ziped = zip(user_random, assets_random, system_users)
            sessions = []
            now = timezone.now()
            month_ago = now - timezone.timedelta(days=30)
            for user, asset, system_user in ziped:
                ip = random_ip()
                date_start = random_datetime(month_ago, now)
                date_end = random_datetime(date_start, date_start + timezone.timedelta(hours=2))
                data = dict(
                    user=str(user), user_id=user.id,
                    asset=str(asset), asset_id=asset.id,
                    system_user=str(system_user), system_user_id=system_user.id,
                    remote_addr=ip,
                    date_start=date_start,
                    date_end=date_end,
                    is_finished=is_finished,
                )
                sessions.append(Session(**data))
            cls.objects.bulk_create(sessions)
            i += 10

    class Meta:
        db_table = "terminal_session"
        ordering = ["-date_start"]
        verbose_name = _('Session record')
        permissions = [
            ('monitor_session', _('Can monitor session')),
            ('share_session', _('Can share session')),
            ('terminate_session', _('Can terminate session')),
            ('validate_sessionactionperm', _('Can validate session action perm')),
        ]

    def __str__(self):
        return "{0.id} of {0.user} to {0.asset}".format(self)
