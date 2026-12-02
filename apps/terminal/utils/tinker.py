import re
from typing import Literal, cast

from django.utils.translation import gettext_lazy as _

from terminal import const


type TinkerVersion = tuple[int, int, int]
type TinkerVersionStatus = Literal['unknown', 'unsupported', 'compatible', 'newer', 'ok']


def parse_tinker_version(value: object) -> TinkerVersion | None:
    if not isinstance(value, str):
        return None
    # Only released versions with three numeric components are supported.
    match = re.fullmatch(r'[vV]?([0-9]+)\.([0-9]+)\.([0-9]+)', value.strip())
    if not match:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def get_tinker_version_status(value: object) -> TinkerVersionStatus:
    version = parse_tinker_version(value)
    if version is None:
        return 'unknown'
    minimum = cast(TinkerVersion, parse_tinker_version(const.TINKER_MIN_VERSION))
    if version < minimum:
        return 'unsupported'
    target = cast(TinkerVersion, parse_tinker_version(const.TINKER_TARGET_VERSION))
    if version < target:
        return 'compatible'
    if version > target:
        return 'newer'
    return 'ok'


def get_tinker_upgrade_message(value: object) -> str:
    if get_tinker_version_status(value) not in ('unknown', 'unsupported'):
        return ''
    return _('Tinker version %(version)s is unavailable for connections. '
             'Upgrade and redeploy this applet host with Tinker %(minimum)s or later.') % {
        'version': value or _('not reported'), 'minimum': const.TINKER_MIN_VERSION,
    }
