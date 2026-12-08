from django.utils import timezone
from django.utils.translation import gettext as _
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from reports.audit_contract import CHAPTERS, THEMES

__all__ = ['ReportTemplateSerializer', 'ReportConfigSerializer']


class ReportTemplateSerializer(serializers.Serializer):
    theme = serializers.ChoiceField(choices=tuple(THEMES))
    chapters = serializers.ListField(
        child=serializers.ChoiceField(choices=(*CHAPTERS, 'scope', 'assessment')),
        allow_empty=False, max_length=len(CHAPTERS) + 2, required=False,
    )
    title = serializers.CharField(max_length=128, required=False, allow_blank=True, default='')
    header = serializers.CharField(max_length=128, required=False, allow_blank=True, default='')
    conclusion = serializers.CharField(max_length=8000, required=False, allow_blank=True, default='')
    show_logo = serializers.BooleanField(default=True)

    def validate(self, attrs: dict) -> dict:
        theme = THEMES[attrs['theme']]
        chapters = attrs.setdefault('chapters', list(theme['chapters']))
        if len(chapters) != len(set(chapters)) or set(chapters) - (set(theme['chapters']) | {'scope', 'assessment'}):
            raise ValidationError({'chapters': _('Chapters are duplicated or do not belong to the selected report theme.')})
        # Ignore retired chapters in drafts opened before the catalogue changed.
        chapters = attrs['chapters'] = [chapter for chapter in chapters if chapter not in {'scope', 'assessment'}]
        if not set(chapters) & {'overview', 'activity', 'security', 'inventory', 'account', 'account_health', 'remediation'}:
            raise ValidationError({'chapters': _('Select at least one chapter containing statistical data.')})
        return attrs


class ReportConfigSerializer(ReportTemplateSerializer):
    start = serializers.DateField()
    end = serializers.DateField()

    def validate(self, attrs: dict) -> dict:
        start, end = attrs['start'], attrs['end']
        if start > end:
            raise ValidationError({'end': _('The end date cannot be earlier than the start date.')})
        if (end - start).days + 1 > 366:
            raise ValidationError({'end': _('A report can cover at most 366 days. Select a shorter date range.')})
        if end > timezone.localdate():
            raise ValidationError({'end': _('The end date cannot be later than today. For the current period, report through today.')})
        attrs = super().validate(attrs)
        theme = THEMES[attrs['theme']]
        attrs['title'] = attrs['title'].strip() or f"{start} — {end} {theme['title']}"
        return attrs
