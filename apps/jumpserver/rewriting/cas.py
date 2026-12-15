from importlib import import_module

from django.utils.functional import SimpleLazyObject
from django_cas_ng.apps import CASConfig


class JumpServerCASConfig(CASConfig):
    def import_models(self) -> None:
        # python-cas 1.6 imports etree at module scope, even for CASError.
        # Only the CAS client needs the proxy. Keep normal lxml imports intact.
        import lxml

        package = lxml.__dict__
        if 'etree' not in package:
            etree = SimpleLazyObject(lambda: import_module('lxml.etree'))
            package.setdefault('etree', etree)
            try:
                import_module('cas')
            finally:
                if package.get('etree') is etree:
                    del package['etree']

        super().import_models()
