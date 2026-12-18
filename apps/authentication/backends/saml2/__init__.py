from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .backends import SAML2Backend

__all__ = ['SAML2Backend']


def __getattr__(name: str) -> type:
    if name not in __all__:
        raise AttributeError(name)
    from . import backends
    return getattr(backends, name)
