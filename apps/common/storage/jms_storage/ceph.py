# -*- coding: utf-8 -*-
#
import os

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
from typing import Any

from django.conf import settings

from .base import ObjectStorage


class CEPHStorage(ObjectStorage):
    def __init__(self, config: dict[str, Any]) -> None:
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
                    connect_timeout=settings.OBJECT_STORAGE_CONNECT_TIMEOUT,
                    read_timeout=settings.OBJECT_STORAGE_READ_TIMEOUT,
                    retries={'total_max_attempts': settings.OBJECT_STORAGE_MAX_ATTEMPTS},
                ),
            )
        except ValueError:
            pass

    def upload(self, src, target):
        try:
            self.client.upload_file(Filename=src, Bucket=self.bucket, Key=target)
            return True, None
        except Exception as e:
            return False, e

    def exists(self, path):
        try:
            self.client.head_object(Bucket=self.bucket, Key=path)
            return True
        except Exception as e:
            return False

    def download(self, src: str, target: str | os.PathLike[str]) -> tuple[bool, Exception | str | None]:
        try:
            os.makedirs(os.path.dirname(target), 0o755, exist_ok=True)
            # Let botocore own the retry budget instead of retrying the whole stream again.
            self.client.download_file(self.bucket, src, target, Config=TransferConfig(num_download_attempts=1))
            return True, None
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
        return 'ceph'
