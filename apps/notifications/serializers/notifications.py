from collections import defaultdict

from django.template import Engine, TemplateSyntaxError
from django.utils.translation import gettext
from rest_framework import serializers

from common.serializers import BulkModelSerializer
from notifications.models import SystemMsgSubscription, UserMsgSubscription


class SystemMsgSubscriptionSerializer(BulkModelSerializer):
    receive_backends = serializers.ListField(child=serializers.CharField())
    message_type_label = serializers.CharField(read_only=True)

    class Meta:
        model = SystemMsgSubscription
        fields = (
            'message_type', 'message_type_label',
            'users', 'groups', 'receive_backends', 'receivers'
        )
        read_only_fields = (
            'message_type', 'message_type_label', 'receivers'
        )
        extra_kwargs = {
            'users': {'allow_empty': True},
            'groups': {'allow_empty': True},
            'receive_backends': {'required': True}
        }

    def update(self, instance, validated_data):
        instance.set_message_type_label()
        return super().update(instance, validated_data)


class SystemMsgSubscriptionByCategorySerializer(serializers.Serializer):
    category = serializers.CharField()
    category_label = serializers.CharField()
    children = SystemMsgSubscriptionSerializer(many=True)


class UserMsgSubscriptionSerializer(BulkModelSerializer):
    receive_backends = serializers.ListField(child=serializers.CharField(), read_only=False)

    class Meta:
        model = UserMsgSubscription
        fields = ('user_id', 'receive_backends',)


class TemplateEditSerializer(serializers.Serializer):
    template_name = serializers.CharField(max_length=256)
    template_content = serializers.CharField(required=False, trim_whitespace=False, max_length=1024 * 1024)
    render_html = serializers.CharField(required=False, trim_whitespace=False, max_length=1024 * 1024)
    subject = serializers.CharField(required=False, trim_whitespace=False, max_length=1024)
    format = serializers.ChoiceField(required=False, choices=('html', 'markdown'))

    def validate_subject(self, value):
        return TemplatePreviewSerializer().validate_subject(value)

    def validate(self, attrs):
        TemplatePreviewSerializer().validate(attrs)
        has_body = 'template_content' in attrs
        has_html = 'render_html' in attrs
        if has_body != has_html:
            field = 'render_html' if has_body else 'template_content'
            raise serializers.ValidationError({field: self.fields[field].error_messages['required']})
        if 'format' in attrs and not has_body:
            raise serializers.ValidationError({'template_content': self.fields['template_content'].error_messages['required']})
        if not has_body and 'subject' not in attrs:
            raise serializers.ValidationError({'template_content': self.fields['template_content'].error_messages['required']})
        return attrs

    def validate_template_name(self, value):
        return TemplatePreviewSerializer().validate_template_name(value)

    def validate_template_content(self, value):
        if not value.strip():
            raise serializers.ValidationError(
                self.fields['template_content'].error_messages['blank'], code='blank'
            )
        safe_engine = Engine(debug=False, libraries={}, builtins=[])
        try:
            safe_engine.from_string(value)
        except TemplateSyntaxError as e:
            raise serializers.ValidationError(
                gettext('Template syntax error at line: %(line)s') % {'line': e.token.lineno}
            )
        return value

    def validate_render_html(self, value):
        return self.validate_template_content(value)


class TemplatePreviewSerializer(serializers.Serializer):
    template_name = serializers.CharField(max_length=256)
    template_content = serializers.CharField(
        required=False, allow_blank=False, trim_whitespace=False, max_length=1024 * 1024
    )
    subject = serializers.CharField(required=False, trim_whitespace=False, max_length=1024)

    def validate_subject(self, value):
        if not value.strip():
            raise serializers.ValidationError(self.fields['subject'].error_messages['blank'], code='blank')
        if '\n' in value or '\r' in value:
            raise serializers.ValidationError(gettext('Email subjects cannot contain line breaks'))
        try:
            value.format_map(defaultdict(str, name='John', username='john', email='john@example.com'))
        except (ValueError, KeyError, IndexError, AttributeError):
            raise serializers.ValidationError(gettext('Invalid user placeholder syntax'))
        return value

    def validate(self, attrs):
        from notifications.user_created_template import USER_CREATED_TEMPLATE
        if 'subject' in attrs and attrs.get('template_name') != USER_CREATED_TEMPLATE:
            raise serializers.ValidationError({'subject': gettext('Read only')})
        return attrs

    def validate_template_name(self, value):
        from notifications.template_preview import get_preview_template
        try:
            get_preview_template(value)
        except serializers.ValidationError:
            raise serializers.ValidationError(gettext('Invalid notification template'))
        return value

    def validate_template_content(self, value):
        if not value.strip():
            raise serializers.ValidationError(
                self.fields['template_content'].error_messages['blank'], code='blank'
            )
        return TemplateEditSerializer().validate_template_content(value)
