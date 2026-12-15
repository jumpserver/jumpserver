from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .backends import RadiusBackend, RadiusRealmBackend, RadiusBaseBackend, CreateUserMixin

__all__ = ['RadiusBackend', 'RadiusRealmBackend', 'RadiusBaseBackend', 'CreateUserMixin']


def __getattr__(name: str) -> type:
    if name not in __all__:
        raise AttributeError(name)
    from . import backends
    return getattr(backends, name)
