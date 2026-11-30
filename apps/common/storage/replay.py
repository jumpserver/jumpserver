import json
import os
import shutil
import tarfile
import time
from itertools import chain

from django.core.files.storage import default_storage

from common.utils import make_dirs, get_logger
from terminal.models import Session
from .base import BaseStorageHandler, get_object_storages, is_storage_available

logger = get_logger(__name__)


def get_session_preferred_storage_name(session):
    """
    会话所属终端(组件)配置的录像存储名, 录像大概率上传在该存储上, 优先在其中查找
    terminal 可能已被删除 (on_delete=DO_NOTHING), 取不到时返回 None 表示无优先存储
    """
    try:
        terminal = session.terminal
    except Exception:
        return None
    return terminal.replay_storage if terminal else None


class ReplayStorageHandler(BaseStorageHandler):
    NAME = 'REPLAY'

    def get_preferred_storage_name(self):
        return get_session_preferred_storage_name(self.obj)

    def get_file_path(self, **kwargs):
        storage = kwargs['storage']
        # 获取外部存储路径名
        session_path = self.obj.find_ok_relative_path_in_storage(storage)
        if not session_path:
            return None, None

        # 通过外部存储路径名后缀，构造真实的本地存储路径
        return session_path, self.obj.get_local_path_by_relative_path(session_path)

    def find_local(self):
        # 存在外部存储上，所有可能的路径名
        session_paths = self.obj.get_all_possible_relative_path()

        # 存在本地存储上，所有可能的路径名
        local_paths = self.obj.get_all_possible_local_path()

        for _local_path in chain(session_paths, local_paths):
            if default_storage.exists(_local_path):
                url = default_storage.url(_local_path)
                return _local_path, url
        return None, f'{self.NAME} not found.'


class SessionPartReplayStorageHandler(object):
    Name = 'SessionPartReplayStorageHandler'

    def __init__(self, obj: Session):
        self.obj = obj
        self._storages = None

    def get_storages(self):
        # 一次下载可能要拉多个分段文件, 存储只构造一次
        if self._storages is None:
            preferred = get_session_preferred_storage_name(self.obj)
            self._storages = get_object_storages(preferred)
        return self._storages

    def find_local_part_file_path(self, part_filename):
        local_path = self.obj.get_replay_part_file_local_storage_path(part_filename)
        if default_storage.exists(local_path):
            url = default_storage.url(local_path)
            return local_path, url
        return None, '{} not found.'.format(part_filename)

    def download_part_file(self, part_filename):
        local_path = self.obj.get_replay_part_file_local_storage_path(part_filename)
        remote_path = self.obj.get_replay_part_file_relative_path(part_filename)

        # 保存到storage的路径
        target_path = os.path.join(default_storage.base_location, local_path)
        target_tmp_path = target_path + f'.tmp{int(time.time())}'
        target_dir = os.path.dirname(target_path)
        if not os.path.isdir(target_dir):
            make_dirs(target_dir, exist_ok=True)

        # 优先查所属终端配置的存储, 未配置或未命中时再查其他存储, 每个存储只查一次
        storages = self.get_storages()
        ok, err = False, None
        for name, storage in storages:
            try:
                if not storage.exists(remote_path):
                    continue
                ok, err = storage.download(remote_path, target_tmp_path)
            except Exception as e:
                ok, err = False, e
            if ok:
                break
        if not storages:
            msg = "Not found {} file, and not remote storage set".format(part_filename)
            return None, msg
        if not ok:
            if err is None:
                unavailable = [name for name, storage in storages if not is_storage_available(storage)]
                err = 'not found in storages'
                if unavailable:
                    err += ', unavailable storages: {}'.format(', '.join(unavailable))
            msg = 'Failed download {} file: {}'.format(part_filename, err)
            logger.error(msg)
            return None, msg
        shutil.move(target_tmp_path, target_path)
        url = default_storage.url(local_path)
        return local_path, url

    def get_part_file_path_url(self, part_filename):
        local_path, url = self.find_local_part_file_path(part_filename)
        if local_path is None:
            local_path, url = self.download_part_file(part_filename)
        return local_path, url

    def prepare_offline_tar_file(self):
        replay_meta_filename = '{}.replay.json'.format(self.obj.id)
        meta_local_path, url_or_error = self.get_part_file_path_url(replay_meta_filename)
        if not meta_local_path:
            raise FileNotFoundError(f'{replay_meta_filename} not found: {url_or_error}')
        meta_local_abs_path = os.path.join(default_storage.base_location, meta_local_path)
        with open(meta_local_abs_path, 'r') as f:
            meta_data = json.load(f)
        if not meta_data:
            raise FileNotFoundError(f'{replay_meta_filename} is empty')
        part_filenames = [part_file.get('name') for part_file in meta_data.get('files', [])]
        for part_filename in part_filenames:
            if not part_filename:
                continue
            local_path, url_or_error = self.get_part_file_path_url(part_filename)
            if not local_path:
                raise FileNotFoundError(f'{part_filename} not found: {url_or_error}')
        dir_path = os.path.dirname(meta_local_abs_path)
        offline_filename = '{}.tar'.format(self.obj.id)
        offline_filename_abs_path = os.path.join(dir_path, offline_filename)
        if not os.path.exists(offline_filename_abs_path):
            with tarfile.open(offline_filename_abs_path, 'w') as f:
                f.add(str(meta_local_abs_path), arcname=replay_meta_filename)
                for part_filename in part_filenames:
                    local_abs_path = os.path.join(dir_path, part_filename)
                    f.add(local_abs_path, arcname=part_filename)
        return offline_filename_abs_path
