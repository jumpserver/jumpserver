from django.core.validators import RegexValidator
from rest_framework import serializers


class WeakPasswordImportErrorRowSerializer(serializers.Serializer):
    row = serializers.IntegerField(min_value=1)
    # Failed input may exceed the dictionary's 1024-character limit. Preserve
    # it in full, up to Excel's cell limit, rather than trimming or truncating it.
    password = serializers.CharField(
        allow_blank=True, trim_whitespace=False, max_length=32767,
        validators=[RegexValidator(r'^[^\x00-\x08\x0b\x0c\x0e-\x1f]*\Z')],
    )
    reason = serializers.CharField(
        trim_whitespace=False, max_length=32767,
        validators=[RegexValidator(r'^[^\x00-\x08\x0b\x0c\x0e-\x1f]*\Z')],
    )


class WeakPasswordImportErrorReportSerializer(serializers.Serializer):
    format = serializers.ChoiceField(choices=['csv', 'xlsx'], default='xlsx')
    rows = WeakPasswordImportErrorRowSerializer(
        many=True, allow_empty=False, max_length=1048575
    )
