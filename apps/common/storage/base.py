import os

from django.conf import settings
from django.core.files.storage import default_storage

from common.db.utils import close_idle_db_connections
from common.storage import jms_storage
from common.utils import get_logger, make_dirs
from terminal.models import ReplayStorage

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
    按查找顺序返回 [(存储名, 存储)]: 优先存储在前, 其余在后, 每个存储只出现一次。
    存储配置一次查完后释放数据库连接, 后面都是访问外部存储的网络操作, 可能很耗时。
    """
    configs = get_replay_storage_configs()
    names = list(configs)
    if preferred in configs:
        names.remove(preferred)
        names.insert(0, preferred)
    close_idle_db_connections()

    storages = []
    for name in names:
        try:
            storages.append((name, jms_storage.get_object_storage(configs[name])))
        except Exception as e:
            logger.error('Init replay storage {} error: {}'.format(name, e))
    return storages


def is_storage_available(storage):
    is_available = getattr(storage, 'is_available', None)
    return is_available() if is_available else True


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

        msg, unavailable = f'Not found {self.NAME} file', []
        for name, storage in storages:
            remote_path, local_path = self.get_file_path(storage=storage)
            if not remote_path:
                if not is_storage_available(storage):
                    unavailable.append(name)
                continue

            # 保存到storage的路径
            target_path = os.path.join(default_storage.base_location, local_path)
            target_dir = os.path.dirname(target_path)
            if not os.path.isdir(target_dir):
                make_dirs(target_dir, exist_ok=True)

            # 直接从找到文件的存储下载, 不再重新探测所有存储
            ok, err = storage.download(remote_path, target_path)
            if ok:
                url = default_storage.url(local_path)
                return local_path, url
            msg = f'Failed download {self.NAME} file from {name}: {err}'
        if unavailable:
            msg += ', unavailable storages: {}'.format(', '.join(unavailable))
        logger.error(msg)
        return None, msg

    def get_file_path_url(self):
        local_path, url = self.find_local()
        if local_path is None:
            local_path, url = self.download()
        return local_path, url
