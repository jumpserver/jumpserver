import secrets
import time

from django.conf import settings
from django.core.cache import cache
from django.db.transaction import non_atomic_requests
from django.http.response import HttpResponse
from django.utils.decorators import method_decorator
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from terminal.utils import ComponentsPrometheusMetricsUtil
from users.models import User


class HealthApiMixin(APIView):
    pass


@method_decorator(non_atomic_requests, name='dispatch')
class HealthCheckView(HealthApiMixin):
    permission_classes = (AllowAny,)

    @staticmethod
    def get_db_status() -> tuple[bool, float]:
        t1 = time.time()
        try:
            ok = User.objects.exists()
            t2 = time.time()
            return ok, t2 - t1
        except Exception:
            return False, time.time() - t1

    @staticmethod
    def get_redis_status():
        key = 'HEALTH_CHECK'

        t1 = time.time()
        try:
            value = '1'
            cache.set(key, '1', 10)
            got = cache.get(key)
            t2 = time.time()

            if value == got:
                return True, t2 - t1
            return False, t2 - t1
        except Exception:
            return False, time.time() - t1

    def get(self, request):
        redis_status, redis_time = self.get_redis_status()
        db_status, db_time = self.get_db_status()
        status = all([redis_status, db_status])
        data = {
            'status': status,
            'db_status': db_status,
            'db_time': db_time,
            'redis_status': redis_status,
            'redis_time': redis_time,
            'time': int(time.time()),
        }
        return Response(data)


class PrometheusMetricsApi(HealthApiMixin):
    permission_classes = (AllowAny,)

    def get(self, request, *args, **kwargs):
        expected_token = str(settings.PROMETHEUS_METRICS_TOKEN or '')
        token = request.query_params.get('token', '')
        if not expected_token or not secrets.compare_digest(token, expected_token):
            return HttpResponse(status=403)

        util = ComponentsPrometheusMetricsUtil()
        metrics_text = util.get_prometheus_metrics_text()
        return HttpResponse(metrics_text, content_type='text/plain; version=0.0.4; charset=utf-8')
