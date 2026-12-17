from terminal.models import default_storage
from .base import BaseStorageHandler


class FTPFileStorageHandler(BaseStorageHandler):
    NAME = 'FTP'

    def get_file_path(self, **kwargs):
        # 只从有该文件的存储下载: 部分存储 (如 OSS、FTP) 会先创建本地文件再请求,
        # 文件不存在时会留下空文件, 之后 find_local 会把空文件当成已下载的文件返回
        storage = kwargs['storage']
        try:
            if not storage.exists(self.obj.filepath):
                return None, None
        except Exception:
            return None, None
        return self.obj.filepath, self.obj.filepath

    def find_local(self):
        local_path = self.obj.filepath
        # 去default storage中查找
        if default_storage.exists(local_path):
            url = default_storage.url(local_path)
            return local_path, url
        return None, None
