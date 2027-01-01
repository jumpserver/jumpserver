# -*- coding: utf-8 -*-
#
import os
import time

import oss2
from typing import Any

from django.conf import settings

from .base import ObjectStorage


class OSSStorage(ObjectStorage):
    def __init__(self, config: dict[str, Any]) -> None:
        self.timeout = (settings.OBJECT_STORAGE_CONNECT_TIMEOUT, settings.OBJECT_STORAGE_READ_TIMEOUT)
        self.endpoint = config.get("ENDPOINT", None)
        self.bucket = config.get("BUCKET", None)
        self.access_key = config.get("ACCESS_KEY", None)
        self.secret_key = config.get("SECRET_KEY", None)
        if self.access_key and self.secret_key:
            self.auth = oss2.Auth(self.access_key, self.secret_key)
        else:
            self.auth = None
        if self.auth and self.endpoint and self.bucket:
            self.client = oss2.Bucket(self.auth, self.endpoint, self.bucket, connect_timeout=self.timeout)
        else:
            self.client = None

    def upload(self, src, target):
        try:
            self.client.put_object_from_file(target, src)
            return True, None
        except Exception as e:
            return False, e

    def exists_strict(self, path: str) -> bool:
        if self.client is None:
            raise OSError('OSS storage unavailable')
        return self.client.object_exists(path)

    def exists(self, path: str) -> bool:
        try:
            return self.exists_strict(path)
        except Exception:
            return False

    def delete(self, path):
        try:
            self.client.delete_object(path)
            return True, None
        except Exception as e:
            return False, e

    def restore(self, path: str) -> None:
        meta = self.client.head_object(path)
        if meta.resp.headers['x-oss-storage-class'] == oss2.BUCKET_STORAGE_CLASS_ARCHIVE:
            if 'x-oss-restore' not in meta.resp.headers:
                self.client.restore_object(path)
            deadline = time.monotonic() + settings.OBJECT_STORAGE_RESTORE_TIMEOUT
            while time.monotonic() < deadline:
                meta = self.client.head_object(path)
                if 'ongoing-request="false"' in meta.resp.headers.get('x-oss-restore', ''):
                    return
                time.sleep(min(5, max(0, deadline - time.monotonic())))
            raise TimeoutError('OSS archive restore timed out')

    def download(self, src, target):
        try:
            os.makedirs(os.path.dirname(target), 0o755, exist_ok=True)
            self.restore(src)
            self.client.get_object_to_file(src, target)
            return True, None
        except Exception as e:
            return False, e

    def list_buckets(self) -> list[str]:
        service = oss2.Service(self.auth, self.endpoint, connect_timeout=self.timeout)
        buckets = oss2.BucketIterator(service, max_retries=settings.OBJECT_STORAGE_MAX_ATTEMPTS)
        return [bucket.name for bucket in buckets]

    @property
    def type(self):
        return 'oss'
