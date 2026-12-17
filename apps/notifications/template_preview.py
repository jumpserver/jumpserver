"""Read-only notification previews using fixed, non-sensitive example data."""
from copy import deepcopy

from django.utils.translation import gettext
from rest_framework.exceptions import ValidationError

from common.views.template import custom_render_to_string, safe_render_template_string
from common.utils import format_email_subject
from notifications.notifications import CustomMsgTemplateBase
from notifications.user_created_template import USER_CREATED_TEMPLATE, preview_user_created_template
from settings.email_settings import get_email_settings


def get_preview_template(template_name):
    # A path accepted by safe_join is not necessarily a notification template.
    # Restrict previews to the same registered templates exposed by the editor.
    for template in CustomMsgTemplateBase._registry:
        if template.template_name == template_name:
            return template
    raise ValidationError({'template_name': gettext('Invalid notification template')})


def _example_context(template):
    context = {
        item['name']: deepcopy(item.get('default', ''))
        for item in template.contexts if item.get('name')
    }
    return context


def _example_subject(template, context):
    if template.template_name == 'authentication/_msg_oauth_bind.html':
        return str(context['oauth_name']) + ' ' + gettext('binding reminder')
    if template.template_name == 'terminal/_msg_session_sharing.html':
        return str(template.message_type_label) + ' ' + str(context['created_by'])
    return str(template.subject)


def preview_notification_template(values):
    template_name = values['template_name']
    template = get_preview_template(template_name)
    if template_name == USER_CREATED_TEMPLATE:
        # Preserve legacy subject/greeting/body settings and the established
        # sample-only reset link. Never call a message's gen_test_msg method.
        changes = {key: values[key] for key in ('template_content', 'subject') if key in values}
        return preview_user_created_template(changes)

    context = _example_context(template)
    if 'template_content' in values:
        message = safe_render_template_string(values['template_content'], context)
    else:
        # Delivery reads the effective file, not the possibly stale .edit copy.
        message = custom_render_to_string(template_name, context)
    prefix = get_email_settings(('EMAIL_SUBJECT_PREFIX',))['EMAIL_SUBJECT_PREFIX'] or ''
    return {'subject': format_email_subject(_example_subject(template, context), prefix), 'message': message}
