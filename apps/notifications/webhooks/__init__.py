from django.conf import settings


def is_enabled() -> bool:
    """Read at runtime so workers follow license changes without a restart."""
    return settings.XPACK_LICENSE_IS_VALID
