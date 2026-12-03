from string import Formatter

from django.db import models
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import MethodNotAllowed

from common.sdk.sms import BACKENDS
from common.serializers.fields import EncryptedField, PhoneField
from common.validators import PhoneValidator

__all__ = [
    'BaseSMSSettingSerializer',
    'SMSSettingSerializer', 'AlibabaSMSSettingSerializer', 'TencentSMSSettingSerializer',
    'HuaweiSMSSettingSerializer', 'CMPP2SMSSettingSerializer', 'CustomSMSSettingSerializer',
    'SMS_PROVIDER_SERIALIZERS', 'SMS_FIELD_PROVIDERS', 'SMSServicesReadSerializer',
    'sms_service_serializer',
]


class SMSSettingSerializer(serializers.Serializer):
    SMS_ENABLED = serializers.BooleanField(
        default=False, label=_('SMS'), help_text=_('Enable Short Message Service (SMS)')
    )
    SMS_BACKEND = serializers.ChoiceField(
        choices=BACKENDS.choices, default=BACKENDS.ALIBABA, label=_('Provider'),
        help_text=_('Short Message Service (SMS) provider or protocol')
    )
    SMS_CODE_LENGTH = serializers.IntegerField(
        default=4, min_value=4, max_value=16, label=_('Code length'),
        help_text=_('Length of the sent verification code')
    )


class SignTmplPairSerializer(serializers.Serializer):
    SIGN_NAME = serializers.CharField(max_length=256, required=True, label=_('Signature'))
    TEMPLATE_CODE = serializers.CharField(max_length=256, required=True, label=_('Template code'))


class BaseSMSSettingSerializer(serializers.Serializer):
    PREFIX_TITLE = _('SMS')

    SMS_TEST_PHONE = PhoneField(
        validators=[PhoneValidator()], required=False, allow_blank=True, allow_null=True, 
        label=_('Phone')
    )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # data['SMS_BACKEND'] = self.fields['SMS_BACKEND'].default
        return data


class AlibabaSMSSettingSerializer(BaseSMSSettingSerializer):
    ALIBABA_ACCESS_KEY_ID = serializers.CharField(max_length=256, required=True, label=_('Access Key ID'))
    ALIBABA_ACCESS_KEY_SECRET = EncryptedField(
        max_length=256, required=False, label=_('Access Key Secret'),
    )
    ALIBABA_VERIFY_SIGN_NAME = serializers.CharField(max_length=256, required=True, label=_('Signature'))
    ALIBABA_VERIFY_TEMPLATE_CODE = serializers.CharField(max_length=256, required=True, label=_('Template code'))


class TencentSMSSettingSerializer(BaseSMSSettingSerializer):
    TENCENT_SECRET_ID = serializers.CharField(max_length=256, required=True, label=_('Secret ID'))
    TENCENT_SECRET_KEY = EncryptedField(max_length=256, required=False, label=_('Secret Key'))
    TENCENT_SDKAPPID = serializers.CharField(max_length=256, required=True, label=_('SDK APP ID'))
    TENCENT_VERIFY_SIGN_NAME = serializers.CharField(max_length=256, required=True, label=_('Signature'))
    TENCENT_VERIFY_TEMPLATE_CODE = serializers.CharField(max_length=256, required=True, label=_('Template code'))


class HuaweiSMSSettingSerializer(BaseSMSSettingSerializer):
    HUAWEI_APP_KEY = serializers.CharField(max_length=256, required=True, label=_('App Key'))
    HUAWEI_APP_SECRET = EncryptedField(max_length=256, required=False, label=_('App Secret'))
    HUAWEI_SMS_ENDPOINT = serializers.CharField(max_length=1024, required=True, label=_('App Access Address'))
    HUAWEI_SIGN_CHANNEL_NUM = serializers.CharField(max_length=1024, required=True, label=_('Signature channel number'))
    HUAWEI_VERIFY_SIGN_NAME = serializers.CharField(max_length=256, required=True, label=_('Signature'))
    HUAWEI_VERIFY_TEMPLATE_CODE = serializers.CharField(max_length=256, required=True, label=_('Template code'))


class CMPP2SMSSettingSerializer(BaseSMSSettingSerializer):
    CMPP2_HOST = serializers.CharField(max_length=256, required=True, label=_('Host'))
    CMPP2_PORT = serializers.IntegerField(default=7890, label=_('Port'))
    CMPP2_SP_ID = serializers.CharField(max_length=128, required=True, label=_('Enterprise code'))
    CMPP2_SP_SECRET = EncryptedField(max_length=256, required=False, label=_('Shared secret'))
    CMPP2_SRC_ID = serializers.CharField(
        max_length=256, required=False, allow_blank=True, label=_('Original number')
    )
    CMPP2_SERVICE_ID = serializers.CharField(max_length=256, required=True, label=_('Business type'))
    CMPP2_VERIFY_SIGN_NAME = serializers.CharField(max_length=256, required=True, label=_('Signature'))
    CMPP2_VERIFY_TEMPLATE_CODE = serializers.CharField(
        max_length=69, required=True, label=_('Template'),
        help_text=_('Template need contain {code} and Signature + template length does not exceed 67 words. '
                    'For example, your verification code is {code}, which is valid for 5 minutes. '
                    'Please do not disclose it to others.')
    )

    def validate(self, attrs):
        template_fields = {'CMPP2_VERIFY_SIGN_NAME', 'CMPP2_VERIFY_TEMPLATE_CODE'}
        if self.partial and template_fields.isdisjoint(attrs):
            return attrs
        previous = self.instance or {}
        sign_name = attrs.get('CMPP2_VERIFY_SIGN_NAME', previous.get('CMPP2_VERIFY_SIGN_NAME')) or ''
        template_code = attrs.get(
            'CMPP2_VERIFY_TEMPLATE_CODE', previous.get('CMPP2_VERIFY_TEMPLATE_CODE')
        ) or ''
        if template_code.find('{code}') == -1:
            raise serializers.ValidationError(_('The template needs to contain {code}'))
        if len(sign_name + template_code) > 65:
            # 保证验证码内容在一条短信中(长度小于70字), 签名两边的括号和空格占3个字，再减去2个即可(验证码占用4个但占位符6个
            raise serializers.ValidationError(_('Signature + Template must not exceed 65 words'))
        return attrs


class CustomSMSSettingSerializer(BaseSMSSettingSerializer):
    class RequestType(models.TextChoices):
        get = 'get', 'Get'
        post = 'post', 'Post'

    CUSTOM_SMS_URL = serializers.URLField(required=True, label=_("URL"))
    CUSTOM_SMS_API_PARAMS = serializers.JSONField(
        label=_('Parameters'), default={'phone_numbers': '{phone_numbers}', 'code': '{code}'}
    )
    CUSTOM_SMS_REQUEST_METHOD = serializers.ChoiceField(
        default=RequestType.get, choices=RequestType.choices, label=_("Request method")
    )

    def validate_CUSTOM_SMS_API_PARAMS(self, params):
        if not isinstance(params, dict):
            raise serializers.ValidationError(_('A JSON object is required.'))
        if not all(isinstance(value, str) for value in params.values()):
            raise serializers.ValidationError(_('Invalid data type'))
        try:
            formatter = Formatter()
            fields = {
                field for value in params.values()
                for _, field, _, _ in formatter.parse(value) if field is not None
            }
        except ValueError:
            raise serializers.ValidationError(_('Invalid data'))
        if fields != {'phone_numbers', 'code'}:
            raise serializers.ValidationError(
                _('The value in the parameter must contain %s') % '{phone_numbers}, {code}'
            )
        return params


SMS_PROVIDER_SERIALIZERS = {
    BACKENDS.ALIBABA: AlibabaSMSSettingSerializer,
    BACKENDS.TENCENT: TencentSMSSettingSerializer,
    BACKENDS.HUAWEI: HuaweiSMSSettingSerializer,
    BACKENDS.CMPP2: CMPP2SMSSettingSerializer,
    BACKENDS.CUSTOM: CustomSMSSettingSerializer,
    BACKENDS.CUSTOM_FILE: BaseSMSSettingSerializer,
}


class SMSServicesReadSerializer(SMSSettingSerializer):
    """Field metadata and readable settings for switching providers within one form."""

    def get_fields(self):
        fields = super().get_fields()
        for provider_serializer in SMS_PROVIDER_SERIALIZERS.values():
            fields.update(provider_serializer().get_fields())
        return fields

    def to_internal_value(self, data):
        raise MethodNotAllowed(self.context['request'].method)


# Compose the existing DRF field declarations and validation paths for the
# selected provider only. Write-only fields retain their encryption semantics.
class SMSGeneralFormSerializer(SMSSettingSerializer, BaseSMSSettingSerializer):
    pass


_SMS_FORM_SERIALIZERS = {
    name: type(f'{provider.__name__}Form', (SMSSettingSerializer, provider), {})
    for name, provider in SMS_PROVIDER_SERIALIZERS.items()
}
SMS_FIELD_PROVIDERS = {
    field: name
    for name, provider in SMS_PROVIDER_SERIALIZERS.items()
    for field in provider().get_fields() if field != 'SMS_TEST_PHONE'
}


def sms_service_serializer(backend, data):
    selected = _SMS_FORM_SERIALIZERS.get(backend, SMSGeneralFormSerializer)
    unexpected = {key for key in data if key in SMS_FIELD_PROVIDERS and SMS_FIELD_PROVIDERS[key] != backend}
    if unexpected:
        raise serializers.ValidationError({field: _('Invalid SMS platform') for field in unexpected})
    return selected
