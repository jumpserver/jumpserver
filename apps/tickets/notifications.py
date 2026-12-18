import json
from urllib.parse import urljoin

from django.conf import settings
from django.core.cache import cache
from django.forms import model_to_dict
from django.template.loader import render_to_string
from django.utils.translation import gettext_lazy as _

from common.auth.cache import TICKET_DIRECT_APPROVE_KEY
from common.db.encoder import ModelJSONFieldEncoder
from common.sdk.im.wecom import wecom_tool
from common.utils import get_logger, random_string, reverse
from notifications.notifications import UserMessage
from . import const
from .models import Ticket

logger = get_logger(__file__)


class BaseTicketMessage(UserMessage):
    title: ''
    ticket: Ticket
    content_title: str

    def get_ticket_detail_url(self, external=True):
        detail_url = const.TICKET_DETAIL_URL.format(
            id=str(self.ticket.id), type=self.ticket.type
        )
        if not external:
            return detail_url
        return urljoin(settings.SITE_URL, detail_url)

    @property
    def content_title(self):
        raise NotImplementedError

    @property
    def subject(self):
        raise NotImplementedError

    def get_html_context(self):
        return {'ticket_detail_url': self.get_ticket_detail_url()}

    def get_wecom_context(self):
        ticket_detail_url = wecom_tool.wrap_redirect_url(
            self.get_ticket_detail_url(external=False)
        )
        return {'ticket_detail_url': ticket_detail_url}

    def gen_html_string(self, **other_context):
        context = {
            'title': self.content_title, 'content': self.content,
        }
        context.update(other_context)
        message = render_to_string(
            'tickets/_msg_ticket.html', context
        )
        return {'subject': self.subject, 'message': message}

    def get_html_msg(self) -> dict:
        return self.gen_html_string(**self.get_html_context())

    def get_wecom_msg(self):
        message = self.gen_html_string(**self.get_wecom_context())
        return self.html_to_markdown(message)

    @classmethod
    def gen_test_msg(cls):
        return None

    @property
    def content(self):
        content = [
            {'title': _('Ticket basic info'), 'content': self.basic_items},
            {'title': _('Ticket applied info'), 'content': self.spec_items},
        ]
        return content

    def _get_fields_items(self, item_names):
        fields = self.ticket._meta._forward_fields_map
        json_data = json.dumps(model_to_dict(self.ticket), cls=ModelJSONFieldEncoder)
        data = json.loads(json_data)
        items = []

        for name in item_names:
            field = fields[name]
            item = {'name': name, 'title': field.verbose_name}
            value = self.ticket.get_field_display(name, field, data)
            if not value:
                continue
            item['value'] = value
            items.append(item)
        return items

    @property
    def basic_items(self):
        item_names = [
            'serial_num', 'title', 'type', 'state', 'org_id',
            'applicant', 'cc_users', 'comment'
        ]
        return self._get_fields_items(item_names)

    @property
    def spec_items(self):
        from tickets.serializers.ticket.ticket import TicketSerializer
        items = []
        for item in TicketSerializer.get_request_items(self.ticket):
            value = item['value']
            if value in (None, '', []):
                continue
            if isinstance(value, list):
                value = ', '.join(str(part) for part in value)
            items.append({'name': item['name'], 'title': item['label'], 'value': value})
        return items


class TicketAppliedToAssigneeMessage(BaseTicketMessage):
    def __init__(self, user, ticket, task_id=None):
        self.token = random_string(32)
        self.ticket = ticket
        self.task_id = str(task_id) if task_id else None
        super().__init__(user)

    @property
    def content_title(self):
        return _('You have a new ticket from {}').format(self.ticket.applicant)

    @property
    def subject(self):
        title = _('{}: New Ticket - {} ({})').format(
            self.ticket.applicant,
            self.ticket.title,
            self.ticket.get_type_display()
        )
        return title

    def get_backend_msg_mapper(self, backends: list) -> dict:
        from .chat.channels import APP_FIELDS, fingerprint
        messages = super().get_backend_msg_mapper(backends)
        if self.task_id:
            for channel, payload in messages.items():
                if channel in APP_FIELDS and fingerprint(channel):
                    messages[channel] = {**payload, 'approval_task_id': self.task_id}
        return messages

    def get_ticket_approval_url(self, external=True):
        from tickets.plugins import get_ticket_plugin
        if not get_ticket_plugin(self.ticket.type).allow_direct_approval(self.ticket):
            return None

        url = reverse('tickets:direct-approve', kwargs={'token': self.token})
        if not external:
            return url
        return urljoin(settings.SITE_URL, url)

    def get_html_context(self):
        context = super().get_html_context()
        context['ticket_approval_url'] = self.get_ticket_approval_url()
        data = {
            'ticket_id': self.ticket.id,
            'approver_id': self.user.id, 'content': self.content,
            'task_id': self.task_id,
        }
        cache.set(TICKET_DIRECT_APPROVE_KEY.format(token=self.token), data, 3600)
        return context

    @classmethod
    def gen_test_msg(cls):
        from .models import Ticket
        from users.models import User
        ticket = Ticket.objects.first()
        user = User.objects.first()
        return cls(user, ticket)


class TicketProcessedToApplicantMessage(BaseTicketMessage):
    def __init__(self, user, ticket, processor):
        self.ticket = ticket
        self.processor = processor
        super().__init__(user)

    @property
    def content_title(self):
        return _('Your ticket has been processed, processor - {}').format(str(self.processor))

    @property
    def subject(self):
        title = _('Ticket has processed - {} ({})').format(
            self.ticket.title, self.ticket.get_type_display()
        )
        return title

    @classmethod
    def gen_test_msg(cls):
        from .models import Ticket
        from users.models import User
        ticket = Ticket.objects.first()
        user = User.objects.first()
        processor = User.objects.last()
        return cls(user, ticket, processor)


class TicketProcessedToBeneficiaryMessage(TicketProcessedToApplicantMessage):
    @property
    def content_title(self):
        return _('An asset authorization request for you has been processed')


class TicketUpdatedToCcUserMessage(BaseTicketMessage):
    def __init__(self, user, ticket):
        self.ticket = ticket
        super().__init__(user)

    @property
    def content_title(self):
        return _('A ticket you are copied on has been updated')

    @property
    def subject(self):
        return _('Ticket updated - {} ({})').format(
            self.ticket.title, self.ticket.get_type_display()
        )

    @classmethod
    def gen_test_msg(cls):
        from .models import Ticket
        from users.models import User
        ticket = Ticket.objects.first()
        user = User.objects.first()
        return cls(user, ticket)
