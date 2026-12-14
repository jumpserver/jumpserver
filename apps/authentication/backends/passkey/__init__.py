__all__ = ['PasskeyAuthBackend']


def __getattr__(name: str) -> type:
    if name not in __all__:
        raise AttributeError(name)
    from . import backends
    return getattr(backends, name)
