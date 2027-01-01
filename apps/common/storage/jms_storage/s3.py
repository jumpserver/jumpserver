# -*- coding: utf-8 -*-
#
import hashlib
import os
import socket

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
from botocore.exceptions import ClientError
from botocore.exceptions import ConnectionError as BotoConnectionError
from django.conf import settings
from django.core.cache import cache

from common.utils import get_logger
from .base import ObjectStorage

logger = get_logger(__name__)


class S3Storage(ObjectStorage):
    def __init__(self, config):
        self.bucket = config.get("BUCKET", "jumpserver")
        self.region = config.get("REGION", None)
        self.access_key = config.get("ACCESS_KEY", None)
        self.secret_key = config.get("SECRET_KEY", None)
        self.endpoint = config.get("ENDPOINT", None)

        try:
            self.client = boto3.client(
                's3', region_name=self.region,
                aws_access_key_id=self.access_key,
                aws_secret_access_key=self.secret_key,
                endpoint_url=self.endpoint,
                config=Config(
                    request_checksum_calculation='when_required',
                    # botocore 默认连接超时 60s 且会多次重试, 存储连不上时一次请求要卡几分钟
                    connect_timeout=settings.OBJECT_STORAGE_CONNECT_TIMEOUT,
                    read_timeout=settings.OBJECT_STORAGE_READ_TIMEOUT,
                    retries={'total_max_attempts': settings.OBJECT_STORAGE_MAX_ATTEMPTS},
                )
            )
        except ValueError:
            pass

    @property
    def _availability_key(self):
        # 存储是否可达取决于所在节点的网络（如双机房各自的 core）, key 里带上主机名,
        # 多个节点共用一个 Redis 时互不影响; 同一节点的多个 worker 共享
        storage = '{}|{}'.format(self.endpoint, self.bucket)
        return 'OBJECT_STORAGE_UNAVAILABLE_{}_{}'.format(
            socket.gethostname(), hashlib.md5(storage.encode()).hexdigest()
        )

    def is_available(self):
        try:
            return not cache.get(self._availability_key)
        except Exception:
            return True

    def _mark_unavailable(self, error):
        ttl = settings.OBJECT_STORAGE_UNAVAILABLE_TTL
        if ttl <= 0:
            return
        try:
            cache.set(self._availability_key, 1, ttl)
        except Exception:
            return
        logger.warning(
            'S3 storage {} (bucket {}) unreachable, skip it for {}s: {}'.format(
                self.endpoint, self.bucket, ttl, error
            )
        )

    def upload(self, src, target):
        try:
            self.client.upload_file(Filename=src, Bucket=self.bucket, Key=target)
            return True, None
        except Exception as e:
            return False, e

    def exists(self, path: str) -> bool:
        try:
            return self.exists_strict(path)
        except Exception:
            return False

    def exists_strict(self, path: str) -> bool:
        if not self.is_available():
            raise OSError('Replay storage unavailable')
        try:
            self.client.head_object(Bucket=self.bucket, Key=path)
            return True
        except BotoConnectionError as e:
            self._mark_unavailable(e)
            raise
        except ClientError as e:
            code = e.response.get('Error', {}).get('Code')
            if str(code) in ('404', 'NoSuchKey', 'NotFound'):
                return False
            raise

    def download(self, src: str, target: str | os.PathLike[str]) -> tuple[bool, Exception | str | None]:
        if not self.is_available():
            return False, 'storage {} is unavailable'.format(self.endpoint)
        try:
            os.makedirs(os.path.dirname(target), 0o755, exist_ok=True)
            # Let botocore own the retry budget instead of retrying the whole stream again.
            self.client.download_file(self.bucket, src, target, Config=TransferConfig(num_download_attempts=1))
            return True, None
        except BotoConnectionError as e:
            self._mark_unavailable(e)
            return False, e
        except Exception as e:
            return False, e

    def delete(self, path):
        try:
            self.client.delete_object(Bucket=self.bucket, Key=path)
            return True, None
        except Exception as e:
            return False, e

    def generate_presigned_url(self, path, expire=3600):
        try:
            return self.client.generate_presigned_url(
                ClientMethod='get_object',
                Params={'Bucket': self.bucket, 'Key': path},
                ExpiresIn=expire,
                HttpMethod='GET'), None
        except Exception as e:
            return False, e

    def list_buckets(self):
        response = self.client.list_buckets()
        buckets = response.get('Buckets', [])
        result = [b['Name'] for b in buckets if b.get('Name')]
        return result

    @property
    def type(self):
        return 's3'
