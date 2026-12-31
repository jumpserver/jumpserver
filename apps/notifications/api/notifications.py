import os

from django.db import transaction
from django.db.models import QuerySet
from django.utils.decorators import method_decorator
from django.utils.translation import gettext
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.mixins import ListModelMixin, UpdateModelMixin, RetrieveModelMixin
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ViewSet

from common.api import JMSGenericViewSet, RenderToJsonMixin
from common.permissions import OnlySuperUser, IsValidUser
from common.views.template import (
    _get_data_template_path, _get_edit_template_path, get_template_editable_source,
)
from notifications import webhooks
from notifications.backends import BACKEND
from notifications.models import SystemMsgSubscription, UserMsgSubscription
from notifications.notifications import CustomMsgTemplateBase, WebhookDisabledMessage, system_msgs
from notifications.serializers import (
    SystemMsgSubscriptionSerializer, SystemMsgSubscriptionByCategorySerializer,
    UserMsgSubscriptionSerializer,
)
from notifications.serializers import TemplateEditSerializer, TemplatePreviewSerializer
from notifications.template_preview import preview_notification_template
from notifications.user_created_template import (
    USER_CREATED_TEMPLATE, save_user_created_template_content,
    USER_CREATED_FIELDS, is_user_created_template_customized, get_user_created_subject,
    get_user_created_default_content, inline_user_created_legacy_content,
)
from settings.email_settings import get_email_settings

__all__ = (
    'BackendListView', 'SystemMsgSubscriptionViewSet',
    'UserMsgSubscriptionViewSet', 'get_all_test_messages', 'TemplateViewSet',
)


class BackendListView(APIView):
    permission_classes = [IsValidUser]

    def get(self, request):
        data = [
            {
                'name': backend,
                'name_display': backend.label
            }
            for backend in BACKEND if backend.is_enable
        ]
        return Response(data=data)


class SystemMsgSubscriptionViewSet(
    ListModelMixin, UpdateModelMixin, JMSGenericViewSet
):
    lookup_field = 'message_type'
    slug_field = lookup_field
    queryset = SystemMsgSubscription.objects.all()
    serializer_classes = {
        'list': SystemMsgSubscriptionByCategorySerializer,
        'update': SystemMsgSubscriptionSerializer,
        'partial_update': SystemMsgSubscriptionSerializer
    }
    rbac_perms = {
        '*': 'settings.change_systemmsgsubscription'
    }

    def get_queryset(self) -> QuerySet[SystemMsgSubscription]:
        queryset = super().get_queryset()
        if not webhooks.is_enabled():
            queryset = queryset.exclude(message_type=WebhookDisabledMessage.get_message_type())
        return queryset

    def list(self, request: Request, *args: object, **kwargs: object) -> Response:
        data = []
        category_children_mapper = {}

        subscriptions = self.get_queryset()
        msgtype_sub_mapper = {}
        for sub in subscriptions:
            msgtype_sub_mapper[sub.message_type] = sub

        for msg in system_msgs:
            message_type = msg['message_type']
            sub = msgtype_sub_mapper.get(message_type)
            if sub is None:
                continue
            message_type_label = msg['message_type_label']
            category = msg['category']
            category_label = msg['category_label']

            if category not in category_children_mapper:
                children = []

                data.append({
                    'category': category,
                    'category_label': category_label,
                    'children': children
                })
                category_children_mapper[category] = children

            sub.message_type_label = message_type_label
            category_children_mapper[category].append(sub)

        serializer = self.get_serializer(data, many=True)
        return Response(data=serializer.data)


class UserMsgSubscriptionViewSet(ListModelMixin,
                                 RetrieveModelMixin,
                                 UpdateModelMixin,
                                 JMSGenericViewSet):
    lookup_field = 'user_id'
    serializer_class = UserMsgSubscriptionSerializer
    permission_classes = (IsValidUser,)

    def get_queryset(self):
        queryset = UserMsgSubscription.objects.filter(user=self.request.user)
        return queryset


def get_all_test_messages(request):
    import textwrap
    from ..notifications import Message
    from django.shortcuts import HttpResponse
    if not request.user.is_superuser:
        return HttpResponse('没有权限', status=401)

    msgs_cls = Message.get_all_sub_messages()
    html_data = '<h3>HTML 格式 </h3>'
    text_data = '<h3>Text 格式</h3>'

    for msg_cls in msgs_cls:
        try:
            msg = msg_cls.gen_test_msg()
            if not msg:
                continue
            msg_html = msg.html_msg_with_sign['message']
            msg_text = msg.text_msg_with_sign['message']
        except NotImplementedError:
            msg_html = msg_text = '没有实现方法'
        except Exception as e:
            msg_html = msg_text = 'Error: ' + str(e)

        html_data += """
        <h3>{}</h3>
        {}
        <hr />
        """.format(msg_cls.__name__, msg_html)

        text_data += textwrap.dedent("""
        <h3>{}</h3>
        <pre>
        {}
        </pre>
        <br/>
        <hr />
        """).format(msg_cls.__name__, msg_text)
    return HttpResponse(html_data + text_data)


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class TemplateViewSet(RenderToJsonMixin, ViewSet):
    permission_classes = [OnlySuperUser]

    def list(self, request):
        result = []
        metas = [cls.as_dict() for cls in CustomMsgTemplateBase._registry]
        for meta in metas:
            item = {
                'template_name': meta['template_name'],
                'subject': meta.get('subject', ''),
                'label': meta.get('label', meta.get('subject', '')),
                'contexts': meta.get('contexts', []),
                'content': None,
                'effective_content': None,
                'default_content': None,
                'editor_content': None,
                'editor_format': None,
                'content_error': None,
                'source': None,
            }

            edit_path = _get_edit_template_path(meta['template_name'])
            data_path = _get_data_template_path(meta['template_name'])
            item['is_customized'] = os.path.isfile(data_path)
            has_edit = os.path.exists(edit_path)
            has_data = os.path.exists(data_path)
            try:
                legacy_values = None
                if meta['template_name'] == USER_CREATED_TEMPLATE:
                    item['default_subject'] = get_user_created_subject()
                    legacy_values = get_email_settings(USER_CREATED_FIELDS)
                    item['is_customized'] = is_user_created_template_customized(legacy_values)
                    subject = get_user_created_subject(legacy_values[USER_CREATED_FIELDS[0]])
                    item['editable_subject'] = subject
                    item['subject'] = subject
                try:
                    if legacy_values is None:
                        item['default_content'] = get_template_editable_source(meta['template_name'])
                    else:
                        item['default_content'] = inline_user_created_legacy_content(
                            get_user_created_default_content(legacy_values), legacy_values,
                        )
                except Exception:
                    # A missing built-in must not prevent editing a working custom template.
                    if not has_data:
                        raise
                if has_edit or has_data:
                    with open(edit_path if has_edit else data_path, 'r', encoding='utf-8') as f:
                        item['content'] = f.read()
                    item['source'] = 'data'
                if has_data:
                    # New HTML editors need the same file delivery renders,
                    # not a legacy Markdown source from the .edit companion.
                    if has_edit:
                        with open(data_path, 'r', encoding='utf-8') as f:
                            item['effective_content'] = f.read()
                    else:
                        item['effective_content'] = item['content']
                else:
                    rendered = (
                        item['default_content'] if legacy_values is None
                        else get_template_editable_source(meta['template_name'])
                    )
                    item['effective_content'] = rendered
                    if not has_edit:
                        item['template_content'] = rendered
                        item['content'] = rendered
                        item['source'] = 'original'
                effective_source = item['effective_content']
                if legacy_values is not None:
                    item['effective_content'] = (
                        inline_user_created_legacy_content(effective_source, legacy_values)
                        if has_data else item['default_content']
                    )
                if has_edit:
                    # Source and effective HTML are independent. Older editors
                    # had no format marker and always rendered Markdown source.
                    format_path = edit_path + '.format'
                    if os.path.exists(format_path):
                        with open(format_path, encoding='utf-8') as f:
                            editor_format = f.read().strip()
                        if editor_format not in ('html', 'markdown'):
                            raise ValueError('Invalid stored template format')
                    else:
                        editor_format = 'html' if item['content'] == effective_source else 'markdown'
                    item['editor_content'] = item['content']
                    if legacy_values is not None:
                        item['editor_content'] = inline_user_created_legacy_content(
                            item['editor_content'], legacy_values,
                        )
                    item['editor_format'] = editor_format
                else:
                    item['editor_content'] = item['effective_content']
                    item['editor_format'] = 'html'
            except Exception:
                # Keep the editor closed on unreadable effective HTML rather
                # than offering source text that could overwrite live content.
                item['effective_content'] = None
                item['editor_content'] = None
                item['editor_format'] = None
                item['content_error'] = gettext('Unable to load the notification template')
                if not has_edit and not has_data:
                    item['source'] = 'original_error'
            result.append(item)

        return Response(result)

    @action(detail=False, methods=['post'], url_path='preview')
    def preview(self, request):
        # Keep the editor's email-settings permission in addition to the
        # viewset's existing OnlySuperUser gate. License behavior is unchanged.
        if not request.user.has_perm('settings.change_email'):
            self.permission_denied(request)
        serializer = TemplatePreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            return Response(preview_notification_template(serializer.validated_data))
        except Exception:
            return Response(
                {'detail': gettext('Unable to preview the notification template')},
                status=status.HTTP_400_BAD_REQUEST,
            )

    @action(detail=False, methods=['patch'], url_path='edit', name='edit')
    def edit(self, request):
        """保存前端编辑的模板内容到 data/template/<template_name> 目录"""

        serializer = TemplateEditSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        template_name = serializer.validated_data['template_name']
        content = serializer.validated_data.get('template_content')
        render_html = serializer.validated_data.get('render_html')
        subject = serializer.validated_data.get('subject')
        editor_format = serializer.validated_data.get(
            'format', 'html' if content == render_html else 'markdown',
        )

        data_path = _get_data_template_path(template_name)
        edit_path = _get_edit_template_path(template_name)
        data_dir = os.path.dirname(data_path)
        try:
            if template_name == USER_CREATED_TEMPLATE:
                is_customized = save_user_created_template_content(content, render_html, subject, editor_format)
            else:
                os.makedirs(data_dir, exist_ok=True)
                with open(data_path, 'w', encoding='utf-8') as f:
                    f.write(render_html)
                with open(edit_path, 'w', encoding='utf-8') as f:
                    f.write(content)
                with open(edit_path + '.format', 'w', encoding='utf-8') as f:
                    f.write(editor_format)
                is_customized = True
        except Exception as e:
            return Response({'ok': False, 'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response({'ok': True, 'path': data_path, 'is_customized': is_customized})

    @action(detail=False, methods=['post'], url_path='reset', name='reset')
    def reset(self, request):
        template_name = request.data.get('template_name')
        if not template_name:
            return Response({'ok': False, 'error': gettext('template_name is required')}, status=status.HTTP_400_BAD_REQUEST)
        data_path = _get_data_template_path(template_name)
        edit_path = _get_edit_template_path(template_name)
        try:
            if template_name == USER_CREATED_TEMPLATE:
                save_user_created_template_content(reset=True)
            else:
                if os.path.exists(data_path) and os.path.isfile(data_path):
                    os.remove(data_path)
                if os.path.exists(edit_path) and os.path.isfile(edit_path):
                    os.remove(edit_path)
                if os.path.isfile(edit_path + '.format'):
                    os.remove(edit_path + '.format')
        except Exception as e:
            return Response({'ok': False, 'error': str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response({'ok': True, 'path': data_path})
