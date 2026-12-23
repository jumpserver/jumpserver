from collections.abc import Mapping

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.fields import empty

from common.serializers.fields import LabeledChoiceField
from ..const import Scope


class ScopeSerializerMixin(serializers.Serializer):
    scope = LabeledChoiceField(
        choices=Scope.choices, default=Scope.public, label=_("Scope")
    )


class FieldAliasMixin(serializers.Serializer):
    """Serve renamed fields under their old names too, so older clients keep working.

    `field_aliases` maps an old name to the current one: the alias reads and writes the
    same attribute, and both names land in the same validated key.
    """
    field_aliases: dict[str, str] = {}

    def get_fields(self):
        fields = super().get_fields()
        for alias, current in self.field_aliases.items():
            field = fields.get(current)
            if field is None or alias in fields:
                continue
            kwargs = dict(getattr(field, '_kwargs', {}))
            kwargs['source'] = field.source or current
            kwargs['required'] = False
            kwargs.pop('default', None)
            kwargs.setdefault('help_text', _('Deprecated: use {name}').format(name=current))
            fields[alias] = type(field)(*getattr(field, '_args', ()), **kwargs)
        return fields

    def run_validation(self, data=empty):
        try:
            return super().run_validation(data)
        except serializers.ValidationError as exc:
            # Report errors under the name the client sent.
            if isinstance(exc.detail, dict) and isinstance(data, Mapping):
                for alias, current in self.field_aliases.items():
                    if alias in data and current not in data and current in exc.detail:
                        exc.detail[alias] = exc.detail.pop(current)
            raise
