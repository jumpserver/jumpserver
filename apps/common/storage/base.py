import os
import tempfile
from collections.abc import Callable
from pathlib import Path

from django.conf import settings
from django.core.files.storage import default_storage

from common.db.utils import close_idle_db_connections
from common.storage import jms_storage
from common.utils import get_logger, make_dirs
from terminal.models import ReplayStorage, Session
from .jms_storage.base import ObjectStorage

logger = get_logger(__name__)


def get_replay_storage_configs():
    configs = {}
    for storage in ReplayStorage.objects.all():
        if storage.type_sftp:
            continue
        if storage.type_null_or_server:
            continue
        configs[storage.name] = storage.config
    if settings.SERVER_REPLAY_STORAGE:
        configs['SERVER_REPLAY_STORAGE'] = settings.SERVER_REPLAY_STORAGE
    return configs


def get_multi_object_storage(name=None):
    configs = get_replay_storage_configs()
    # 指定存储名时仅构造该存储, 用于优先直连文件所在的存储, 避免遍历探测
    if name is not None:
        configs = {name: configs[name]} if name in configs else {}
    if not configs:
        return None
    storage = jms_storage.get_multi_object_storage(configs)
    return storage


def get_object_storages(preferred=None):
    """
    返回按查找顺序、用到时才初始化的存储, 见 ObjectStorages。
    存储配置一次查完后释放数据库连接, 后面都是访问外部存储的网络操作, 可能很耗时。
    """
    configs = get_replay_storage_configs()
    close_idle_db_connections()
    return ObjectStorages(configs, preferred)


class ReplayManifestCached(FileExistsError):
    """A concurrent request has already selected the manifest and its store."""


def _install_download(
        temporary: str, target: str, session_id: str, revision: str | None, should_replace: Callable[[], bool] | None,
) -> bool:
    if revision is None:
        os.replace(temporary, target)
        return True
    with Session.replay_metadata_lock(session_id):
        if revision != Session.replay_metadata_revision(session_id):
            return False
        # Parallel cache misses can download different versions from different
        # stores. Only the winner may use its backend as the signature source.
        if target.endswith('.replay.json'):
            if os.path.exists(target):
                raise ReplayManifestCached(target)
            # A partial eviction may have left another backend's signature.
            # Detach it before the new manifest is visible, even if fetching
            # its own signature later fails. Unpaired uploads live in .pending.
            Path(target).with_suffix('.sig').unlink(missing_ok=True)
        if should_replace is None or should_replace():
            os.replace(temporary, target)
        return True


def download_to_file(
        storage: ObjectStorage, remote_path: str, target_path: str, validator: Callable[[str], object] | None = None,
        *, should_replace: Callable[[], bool] | None = None,
) -> tuple[bool, Exception | str | None]:
    """
    先下载到同目录的临时文件, 成功后再改名为目标文件 (改名是原子操作)。
    下载中途失败时不会留下不完整的目标文件, 否则之后它会被当成已下载的文件返回
    """
    # mkstemp 只用来取不重复的文件名, 文件由存储下载时创建 (mkstemp 创建的文件权限是 600)
    fd, tmp_path = tempfile.mkstemp(
        prefix='{}.tmp-'.format(os.path.basename(target_path)), dir=os.path.dirname(target_path)
    )
    os.close(fd)
    os.remove(tmp_path)
    name = os.path.basename(target_path)
    session_id = name.partition('.replay.')[0]
    guarded = Session.is_replay_metadata(session_id, name)
    try:
        # Keep network I/O outside the lock. If a publication completed while
        # we were fetching, discard its predecessor and fetch the current file.
        for _ in range(2):
            revision = Session.replay_metadata_revision(session_id) if guarded else None
            ok, err = storage.download(remote_path, tmp_path)
            if not ok:
                return ok, err
            if validator is not None:
                validator(tmp_path)
            if _install_download(tmp_path, target_path, session_id, revision, should_replace):
                return ok, err
            os.remove(tmp_path)
        raise OSError('Recording metadata changed during download')
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)


def is_storage_available(storage):
    is_available = getattr(storage, 'is_available', None)
    return is_available() if is_available else True


class ObjectStorages(object):
    """
    按查找顺序迭代 (存储名, 存储): 优先存储在前, 其余在后, 每个存储只出现一次。
    存储在迭代到时才初始化, 在优先存储里找到文件时不会初始化其他存储,
    其他存储初始化失败或很慢 (如 FTP 初始化时就会连接) 不影响从优先存储下载。
    初始化结果会缓存, 多次迭代 (如下载多个分段文件) 不会重复初始化。
    """

    def __init__(self, configs, preferred=None):
        self.configs = configs
        self.names = list(configs)
        if preferred in configs:
            self.names.remove(preferred)
            self.names.insert(0, preferred)
        self._storages = {}
        self._unavailable = []

    def __bool__(self):
        return bool(self.names)

    def __iter__(self):
        # 记录本次遍历中不可用的存储 (初始化失败, 或调用方用完后不可用)。
        # 不可用状态有过期时间, 后面的存储很慢时遍历完再查可能已经过期, 所以每个存储用完马上记录
        self._unavailable = []
        for name in self.names:
            storage = self._get_storage(name)
            if storage is None:
                self._unavailable.append(name)
                continue
            yield name, storage
            if not is_storage_available(storage):
                self._unavailable.append(name)

    def _get_storage(self, name):
        if name not in self._storages:
            try:
                storage = jms_storage.get_object_storage(self.configs[name])
            except Exception as e:
                logger.error('Init replay storage {} error: {}'.format(name, e))
                storage = None
            self._storages[name] = storage
        return self._storages[name]

    def get_unavailable_names(self):
        # 最近一次完整遍历中不可用的存储
        return list(self._unavailable)


class BaseStorageHandler(object):
    NAME = ''

    def __init__(self, obj):
        self.obj = obj

    def get_file_path(self, **kwargs):
        # return remote_path, local_path
        raise NotImplementedError

    def find_local(self):
        raise NotImplementedError

    def get_preferred_storage_name(self):
        # 文件优先查找的存储名, 返回 None 表示直接遍历所有存储
        return None

    def download(self):
        # 优先查文件所属的存储, 未指定或未命中时再查其他存储
        storages = get_object_storages(self.get_preferred_storage_name())
        if not storages:
            msg = f"Not found {self.NAME} file, and not remote storage set"
            return None, msg

        msg = f'Not found {self.NAME} file'
        for name, storage in storages:
            remote_path, local_path = self.get_file_path(storage=storage)
            if not remote_path:
                continue

            # 保存到storage的路径
            target_path = os.path.join(default_storage.base_location, local_path)
            target_dir = os.path.dirname(target_path)
            if not os.path.isdir(target_dir):
                make_dirs(target_dir, exist_ok=True)

            # 直接从找到文件的存储下载, 不再重新探测所有存储; 下载出错时继续查其他存储
            try:
                ok, err = download_to_file(storage, remote_path, target_path)
            except ReplayManifestCached:
                return self.find_local()
            except Exception as e:
                ok, err = False, e
            if ok:
                url = default_storage.url(local_path)
                return local_path, url
            msg = f'Failed download {self.NAME} file from {name}: {err}'
        unavailable = storages.get_unavailable_names()
        if unavailable:
            msg += ', unavailable storages: {}'.format(', '.join(unavailable))
        logger.error(msg)
        return None, msg

    def get_file_path_url(self):
        local_path, url = self.find_local()
        if local_path is None:
            local_path, url = self.download()
        return local_path, url
