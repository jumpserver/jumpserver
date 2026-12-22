from django.db.models import TextChoices
from django.utils.translation import gettext_lazy as _

# Subscribes a webhook to every event, including event types added later.
ALL_EVENTS = '*'


class WebhookFormat(TextChoices):
    JUMPSERVER = 'jumpserver', _('JumpServer JSON')
    CUSTOM = 'custom', _('Custom JSON')
    FEISHU = 'feishu', _('FeiShu bot')
    LARK = 'lark', _('Lark bot')
    DINGTALK = 'dingtalk', _('DingTalk bot')
    WECOM = 'wecom', _('WeCom bot')
    SLACK = 'slack', _('Slack incoming webhook')

    @classmethod
    def bot_formats(cls) -> tuple['WebhookFormat', ...]:
        return cls.FEISHU, cls.LARK, cls.DINGTALK, cls.WECOM, cls.SLACK


class WebhookMethod(TextChoices):
    POST = 'POST', 'POST'
    PUT = 'PUT', 'PUT'
    PATCH = 'PATCH', 'PATCH'


class DeliveryStatus(TextChoices):
    PENDING = 'pending', _('Pending')
    SUCCESS = 'success', _('Success')
    FAILED = 'failed', _('Failed')


class AttemptResult(TextChoices):
    PENDING = 'pending', _('Pending')
    SUCCESS = 'success', _('Success')
    FAILED = 'failed', _('Failed')


# Seconds to wait after each failed attempt. The number of entries plus one is
# the attempt limit for one delivery round.
RETRY_DELAYS = (10, 60, 300, 1800, 7200)
MAX_ATTEMPTS = len(RETRY_DELAYS) + 1
DELIVERY_TTL = 24 * 60 * 60
CLAIM_LEASE = 30
# Disable a webhook after this many deliveries in a row fail all their attempts.
AUTO_DISABLE_FAILURES = 10
