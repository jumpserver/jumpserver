import json
from typing import Any

import requests
from django.conf import settings
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext as _, pgettext

from common.sdk.im.dingtalk import DingTalk
from common.sdk.im.feishu import FeiShu
from common.sdk.im.lark import Lark
from common.sdk.im.slack import SlackRequests
from tickets.const import TicketState
from tickets.models import Ticket, TicketChatCard
from tickets.plugins import get_ticket_plugin
from tickets.plugins.login_asset_confirm.plugin import login_targets
from tickets.workflow.const import TaskState


def decision_proof(card: TicketChatCard, decision: str) -> str:
    # Bind each template button to its individual recipient.
    value = f'{card.pk}/{card.application}/{card.recipient}/{decision}'
    return salted_hmac('dingtalk-ticket-card', value, algorithm='sha256').hexdigest()


def state_label(state: str) -> str:
    if state == TaskState.pending:
        return str(TicketState.pending.label)
    if state == TaskState.rejected:
        return pgettext('Ticket approval status', 'Rejected')
    if state == TaskState.expired:
        return pgettext('Ticket approval status', 'Expired')
    return _('Review in JumpServer') if state == 'review_required' else str(TaskState(state).label)


def preview_text(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[:limit - 1] + '…'


def field_summary(fields: list[tuple[str, str]], budget: int) -> str:
    if not fields:
        return ''
    # Even an unusually large custom form must leave space for labels, values and separators.
    max_rows = budget // 6
    if len(fields) > max_rows:
        fields = [*fields[:max_rows - 1], ('', '…')]
    count = len(fields)
    # Keep complete labels whenever they leave at least one character per value.
    label_limit = 48
    if sum(min(len(label), label_limit) + (2 if label else 0) + 2 for label, _ in fields) > budget:
        label_limit = min(label_limit, budget // count - 4)
    prefixes = [f'{preview_text(label, label_limit)}: ' if label else '' for label, _ in fields]
    available = budget - sum(map(len, prefixes)) - (count - 1)
    lines = [''] * count
    # Allocate short values first so a long asset list cannot crowd out an account or expiry date.
    for position, index in enumerate(sorted(range(count), key=lambda i: len(fields[i][1]))):
        value = fields[index][1]
        shown = preview_text(value, min(120, available // (count - position)))
        lines[index] = prefixes[index] + shown
        available -= len(shown)
    return '\n'.join(lines)


def lark_content(card: TicketChatCard, title: str, details: str, url: str, state: str) -> dict:
    def plain(value: str) -> dict:
        return {'tag': 'plain_text', 'content': value}

    buttons = []
    if state == TaskState.pending:
        for key, label in [('approve', _('Approve')), ('reject', _('Reject'))]:
            buttons.append({'tag': 'button', 'text': plain(label), 'type': 'primary' if key == 'approve' else 'default',
                            'value': {'card': str(card.pk), 'decision': key}})
    buttons.append({'tag': 'button', 'text': plain(_('View details')), 'url': url})
    header_colors: dict[str, str] = {TaskState.pending: 'blue', TaskState.approved: 'green', TaskState.rejected: 'red'}
    return {'config': {'update_multi': True}, 'header': {'title': plain(title), 'template': header_colors.get(state, 'grey')},
            'elements': [{'tag': 'div', 'text': plain(details)}, {'tag': 'note', 'elements': [plain(state_label(state))]},
                         {'tag': 'action', 'actions': buttons}]}


def slack_blocks(card: TicketChatCard, title: str, details: str, url: str, state: str) -> list:
    def plain(value: str) -> dict:
        return {'type': 'plain_text', 'text': value}

    buttons = []
    if state == TaskState.pending:
        for key, label in [('approve', _('Approve')), ('reject', _('Reject'))]:
            buttons.append({'type': 'button', 'text': plain(label), 'value': str(card.pk), 'action_id': key})
    buttons.append({'type': 'button', 'text': plain(_('View details')), 'url': url, 'action_id': 'ticket_details'})
    return [{'type': 'header', 'text': plain(title)}, {'type': 'section', 'text': plain(details)},
            {'type': 'context', 'elements': [plain(state_label(state))]}, {'type': 'actions', 'elements': buttons}]


def ding_params(card: TicketChatCard, title: str, details: str, url: str, state: str) -> dict:
    return {'title': title, 'details': details, 'url': url, 'state': state,
            'status': state_label(state),
            **{action: f'{action}.{decision_proof(card, action)}' for action in ('approve', 'reject')}}


def ding_request(method: str, endpoint: str, body: dict) -> dict:
    client = DingTalk(settings.DINGTALK_APPKEY, settings.DINGTALK_APPSECRET, settings.DINGTALK_AGENTID, timeout=5)
    response = requests.request(method, 'https://api.dingtalk.com/v1.0/card/' + endpoint,
                                headers={'x-acs-dingtalk-access-token': client._request.access_token},
                                json=body, timeout=5)
    response.raise_for_status()
    return response.json() if response.content else {}


def _wecom_fields(ticket: Ticket, items: list[dict]) -> list[tuple[str, str]]:
    # WeCom renders at most six rows. Keep each login account beside its own asset.
    if ticket.type == 'login_asset_confirm':
        instance = getattr(ticket, 'workflow_instance', None)
        targets = login_targets(instance.context) if instance else []
        if len(targets) > 1:
            fields = []
            visible = targets if len(targets) <= 3 else targets[:2]
            for number, (asset, account) in enumerate(visible, 1):
                fields.extend([(f"{_('Asset')} {number}", asset), (_('Account'), account)])
            if len(visible) < len(targets):
                fields.append((_('Asset'), f'… (+{len(targets) - len(visible)})'))
            return fields

    labels = {'apply_run_asset': _('Asset'), 'apply_run_command': _('Command')}
    if ticket.type == 'apply_asset' and len(items) > 6:
        # Keep the granted actions and expiry visible even with many optional fields.
        order = ('apply_users', 'apply_assets', 'apply_accounts', 'apply_actions', 'apply_date_expired')
        priority = {name: i for i, name in enumerate(order)}
        items = sorted(items, key=lambda row: priority.get(row.get('name', ''), len(order)))
    fields = []
    for row in items:
        name = row.get('name', '')
        if name in ('apply_from_session', 'apply_from_cmd_filter_acl', 'apply_expire_soon_notice_minutes'):
            continue
        if name == 'resource_description' and not ticket.comment:
            continue
        if name in ('apply_run_user', 'apply_login_user') and row['value'] == str(ticket.applicant):
            continue
        if name == 'reason' and row['value'] == ticket.comment:
            continue
        fields.append((labels.get(name, str(row['title'])), str(row['value'])))
    if len(fields) > 6:
        fields = [*fields[:5], (_('Detail'), f'… (+{len(fields) - 5})')]
    return fields


def wecom_card(card: TicketChatCard, ticket: Ticket, items: list[dict], url: str, state: str) -> dict:
    pending = state == TaskState.pending
    applicant = (ticket.applicant.name or ticket.applicant.username) if ticket.applicant else '-'
    template: dict[str, Any] = {
        'card_type': 'button_interaction' if pending else 'text_notice', 'task_id': str(card.pk),
        'source': {'desc': f"{preview_text(applicant, 10)} · {preview_text(ticket.org_name, 10)}"},
        'main_title': {'title': preview_text(ticket.title, 26),
                       'desc': f'{get_ticket_plugin(ticket.type).label} · {state_label(state)} · {ticket.serial_num}'},
        'card_action': {'type': 1, 'url': url},
    }
    # The desktop client clips quote_text to three lines regardless of its payload length.
    reason = ticket.comment or ticket.request_data.get('resource_description')
    if reason:
        template['quote_area'] = {'type': 0, 'title': _('Application reason'), 'quote_text': preview_text(reason, 56)}
    rows = _wecom_fields(ticket, items)
    if rows:
        template['horizontal_content_list'] = [
            {'keyname': preview_text(key, 10 if key.isascii() else 5), 'value': preview_text(value, 30)}
            for key, value in rows
        ]
    if pending:
        template['button_list'] = [{'text': _('Approve'), 'key': 'approve', 'style': 1},
                                   {'text': _('Reject'), 'key': 'reject', 'style': 2},
                                   {'text': _('Detail'), 'type': 1, 'url': url, 'style': 2}]
    return template


def publish(card: TicketChatCard, title: str, details: str, url: str, state: str, *, update: bool) -> dict:
    channel = card.channel
    if channel in ('feishu', 'lark'):
        cls = FeiShu if channel == 'feishu' else Lark
        prefix = channel.upper()
        client = cls(getattr(settings, prefix + '_APP_ID'), getattr(settings, prefix + '_APP_SECRET'), timeout=5)
        content = lark_content(card, title, details, url, state)
        endpoint = client.url_instance.send_message
        lark_body = {'content': json.dumps(content, ensure_ascii=False)}
        if update:
            endpoint += '/' + card.message_id
        else:
            lark_body.update(receive_id=card.recipient, msg_type='interactive', uuid=str(card.pk))
        # Keep Unicode as UTF-8 on the wire; JSON surrogate escapes can exceed the 30 KB request limit.
        result = client._requests.request(
            'patch' if update else 'post', endpoint, params=None if update else {'receive_id_type': 'user_id'},
            data=json.dumps(lark_body, ensure_ascii=False).encode('utf-8'), headers={'Content-Type': 'application/json'},
        )
        return {} if update else {'message_id': result['data']['message_id']}
    if channel == 'slack':
        slack = SlackRequests(bot_token=settings.SLACK_BOT_TOKEN)
        body: dict[str, Any] = {'channel': card.conversation if update else card.recipient, 'text': title,
                                'blocks': slack_blocks(card, title, details, url, state),
                                'unfurl_links': False, 'unfurl_media': False}
        if update:
            body['ts'] = card.message_id
        data = slack.request('post', 'https://slack.com/api/chat.' + ('update' if update else 'postMessage'),
                             json=body, timeout=5)
        return {'message_id': data['ts'], 'conversation': data['channel']}
    if channel != 'dingtalk':
        raise ValueError('Unexpected card transport')
    params = {'cardParamMap': ding_params(card, title, details, url, state)}
    if update:
        ding_request('put', 'instances', {'outTrackId': str(card.pk), 'cardData': params})
        return {}
    result = ding_request('post', 'instances/createAndDeliver', {
        'outTrackId': str(card.pk), 'cardTemplateId': settings.DINGTALK_CARD_TEMPLATE_ID, 'cardData': params,
        'callbackType': 'STREAM', 'userIdType': 1,
        'openSpaceId': 'dtv1.card//IM_ROBOT.' + card.recipient, 'imRobotOpenSpaceModel': {'supportForward': False},
        'imRobotOpenDeliverModel': {'spaceType': 'IM_ROBOT', 'robotCode': settings.DINGTALK_APPKEY},
    })
    deliveries = result.get('result', {}).get('deliverResults', [])
    if not deliveries or not all(item.get('success') for item in deliveries):
        raise ValueError('DingTalk could not deliver the approval card')
    return {'message_id': str(card.pk)}
