import uuid

from django.test import SimpleTestCase
from django.urls import resolve


def is_non_atomic(path):
    return bool(getattr(resolve(path).func, '_non_atomic_requests', set()))


class DownloadRouteTransactionTests(SimpleTestCase):
    # 要从外部存储拉取文件的路由不放在请求事务里, 避免长事务; 同一个 ViewSet 的其他路由不受影响
    def test_only_ftp_file_download_route_skips_request_transaction(self):
        pk = uuid.uuid4()
        self.assertTrue(is_non_atomic('/api/v1/audits/ftp-logs/{}/file/download/'.format(pk)))
        self.assertFalse(is_non_atomic('/api/v1/audits/ftp-logs/'))
        self.assertFalse(is_non_atomic('/api/v1/audits/ftp-logs/{}/'.format(pk)))

    def test_only_replay_index_route_skips_request_transaction(self):
        pk = uuid.uuid4()
        self.assertTrue(is_non_atomic('/api/v1/terminal/sessions/{}/replay-index/'.format(pk)))
        self.assertFalse(is_non_atomic('/api/v1/terminal/sessions/{}/replay/'.format(pk)))
