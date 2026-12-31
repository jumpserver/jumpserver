from collections.abc import Iterable
from importlib import import_module
from typing import Protocol, runtime_checkable

from django.conf import settings
from django.contrib.sessions.backends.cache import (
    SessionStore as DjangoSessionStore
)
from django.core.cache import caches
from django.core.exceptions import ImproperlyConfigured
from django.db.models import QuerySet

from . import SessionSaveMixin

SESSION_SCAN_BATCH_SIZE = 500


class SessionStore(SessionSaveMixin, DjangoSessionStore):
    pass


@runtime_checkable
class SessionKeyCache(Protocol):
    def iter_keys(self, pattern: str, /, *, itersize: int) -> Iterable[str]: ...


class RedisUserSessionManager:
    def remove(self, session_key):
        try:
            session_store = import_module(settings.SESSION_ENGINE).SessionStore(session_key)
            session_store.delete()
        except Exception:
            pass

    @staticmethod
    def check_active(session_key):
        from . import session_login_policies
        return bool(session_login_policies([session_key]).get(session_key))

    def get_active_keys(self):
        from . import session_login_policies
        return [key for key, policy in session_login_policies(self.get_keys()).items() if policy]

    @staticmethod
    def get_keys(*, as_subquery: bool = False) -> list[str] | QuerySet:
        session_store_cls = import_module(settings.SESSION_ENGINE).SessionStore
        if hasattr(session_store_cls, 'get_model_class'):
            from django.utils import timezone
            keys = session_store_cls.get_model_class().objects.filter(
                expire_date__gt=timezone.now(),
            ).values_list('session_key', flat=True)
            return keys if as_subquery else list(keys)
        cache_key_prefix = session_store_cls.cache_key_prefix
        cache = caches[settings.SESSION_CACHE_ALIAS]
        if not isinstance(cache, SessionKeyCache):
            raise ImproperlyConfigured('The session cache must support iter_keys to list online sessions.')
        keys = cache.iter_keys(f'{cache_key_prefix}*', itersize=SESSION_SCAN_BATCH_SIZE)
        # Redis SCAN may return the same key more than once.
        return list(dict.fromkeys(k.removeprefix(cache_key_prefix) for k in keys))


user_session_manager = RedisUserSessionManager()
