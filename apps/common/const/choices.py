from typing import TYPE_CHECKING

from django.conf import settings
from django.db import models
from django.utils.functional import SimpleLazyObject
from django.utils.translation import gettext_lazy as _, override, pgettext_lazy

if TYPE_CHECKING:
    from pycountry.db import Country

ADMIN = 'Admin'
USER = 'User'
AUDITOR = 'Auditor'


def get_country_phone_codes() -> list[tuple[str, int]]:
    import phonenumbers

    # Use the calling-code index without loading the validation rules for every region.
    calling_codes = {
        region: code
        for code, regions in phonenumbers.COUNTRY_CODE_TO_REGION_CODE.items()
        for region in regions
    }
    return [(region, calling_codes[region]) for region in phonenumbers.SUPPORTED_REGIONS]


def get_country(region_code: str) -> 'Country | None':
    import pycountry

    return pycountry.countries.get(alpha_2=region_code)


def get_country_phone_choices() -> list[dict]:
    codes = get_country_phone_codes()
    choices = []
    for code, phone in codes:
        country = get_country(code)
        if not country:
            continue
        country_name = country.name
        flag = country.flag

        if country.name == 'China':
            country_name = _('China')

        if code == 'TW':
            country_name = 'Taiwan'
            china = get_country('CN')
            if china:
                flag = china.flag
        choices.append({
            'name': country_name,
            'phone_code': f'+{phone}',
            'flag': flag,
            'code': code,
        })

    # Preserve the startup order regardless of the first request's language.
    with override(settings.LANGUAGE_CODE):
        choices.sort(key=lambda x: x['name'])
    return choices


class Trigger(models.TextChoices):
    manual = 'manual', _('Manual')
    timing = 'timing', _('Timing')


class Status(models.TextChoices):
    ready = 'ready', _('Ready')
    pending = 'pending', pgettext_lazy('Execution status', 'Pending')
    running = 'running', _("Running")
    success = 'success', _("Success")
    failed = 'failed', _("Failed")
    error = 'error', _("Error")
    canceled = 'canceled', _("Canceled")


class Language(models.TextChoices):
    en = 'en', 'English'
    zh_hans = 'zh-hans', '中文简体'
    zh_hant = 'zh-hant', '中文繁體'
    fr = 'fr', 'Français'
    ja = 'ja', '日本語',
    pt_br = 'pt-br', 'Português (Brasil)'
    es = 'es', 'Español'
    ru = 'ru', 'Русский'
    ko = 'ko', '한국어'
    vi = 'vi', 'Tiếng Việt'
    tr = 'tr', 'Türkçe'

    @classmethod
    def choices_supported(cls):
        _choices = []
        code_mapper = cls.get_code_mapper()
        supported = [ code_mapper.get(code, code) for code in settings.LANGUAGES_SUPPORTED ]
        for code, label in cls.choices:
            if code in supported:
                _choices.append((code, label))
        if not _choices:
            return cls.choices
        return _choices

    @classmethod
    def get_code_mapper(cls):
        code_mapper = {code: code for code, name in cls.choices}
        code_mapper.update({
            'fr-fr': cls.fr.value,
            'fr-ca': cls.fr.value,
            'fr-be': cls.fr.value,
            'fr-ch': cls.fr.value,
            'zh': cls.zh_hans.value,
            'zh-cn': cls.zh_hans.value,
            'zh-tw': cls.zh_hant.value,
            'zh-hk': cls.zh_hant.value,
        })
        return code_mapper

    @classmethod
    def to_internal_code(cls, code: str, default='en', with_filename=False):
        code_mapper = cls.get_code_mapper()
        code = code.lower()
        code = code_mapper.get(code) or code_mapper.get(default)
        if with_filename:
            cf_mapper = {
                cls.zh_hans.value: 'zh',
            }
            code = cf_mapper.get(code, code)
            code = code.replace('-', '_')
        return code

    @classmethod
    def get_other_codes(cls, code):
        code_mapper = cls.get_code_mapper()
        other_codes = [other_code for other_code, _code in code_mapper.items() if code == _code]
        return other_codes


class ConfirmOrIgnore(models.TextChoices):
    pending = '0', _('Pending')
    confirmed = '1', _('Confirmed')
    ignored = '2', _('Ignored')


COUNTRY_CALLING_CODES = SimpleLazyObject(get_country_phone_choices)


class LicenseEditionChoices(models.TextChoices):
    COMMUNITY = 'community', _('Community edition')
    BASIC = 'basic', _('Basic edition')
    STANDARD = 'standard', _('Standard edition')
    PROFESSIONAL = 'professional', _('Professional edition')
    ULTIMATE = 'ultimate', _('Ultimate edition')

    @staticmethod
    def from_key(key: str):
        for choice in LicenseEditionChoices:
            if choice == key:
                return choice
        return LicenseEditionChoices.COMMUNITY

    @staticmethod
    def parse_license_edition(info):
        count = info.get('license', {}).get('count', 0)

        if 0 < count <= 50:
            return LicenseEditionChoices.BASIC
        elif count <= 500:
            return LicenseEditionChoices.STANDARD
        elif count <= 5000:
            return LicenseEditionChoices.PROFESSIONAL
        elif count > 5000:
            return LicenseEditionChoices.ULTIMATE
        else:
            return LicenseEditionChoices.COMMUNITY
