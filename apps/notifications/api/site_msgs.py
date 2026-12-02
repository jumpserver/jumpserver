from typing import TYPE_CHECKING, cast

from rest_framework.decorators import action
from rest_framework.mixins import ListModelMixin, RetrieveModelMixin
from rest_framework.request import Request
from rest_framework.response import Response
from django.shortcuts import get_object_or_404

from common.api import JMSGenericViewSet
from common.const.http import GET, PATCH, POST
from common.permissions import IsValidUser, OnlySuperUser
from common.utils.http import is_true
from ..serializers import (
    SiteMessageSerializer, SiteMessageIdsSerializer,
    SiteMessageSendSerializer,
)
from ..site_msg import SiteMessageUtil
from ..models import MessageContent, SiteMessage

if TYPE_CHECKING:
    from users.models import User


__all__ = ('SiteMessageViewSet',)


class SiteMessageViewSet(ListModelMixin, RetrieveModelMixin, JMSGenericViewSet):
    queryset = SiteMessage.objects.none()
    permission_classes = (IsValidUser,)
    serializer_classes = {
        'default': SiteMessageSerializer,
        'mark_as_read': SiteMessageIdsSerializer,
        'send': SiteMessageSendSerializer,
    }
    filterset_fields = ('has_read',)

    def get_queryset(self):
        user = cast('User', self.request.user)
        has_read = self.request.query_params.get('has_read')

        if has_read is None:
            msgs = SiteMessageUtil.get_user_all_msgs(user.id)
        else:
            msgs = SiteMessageUtil.filter_user_msgs(user.id, has_read=is_true(has_read))
        return msgs

    @action(methods=[GET], detail=False, url_path='unread-total')
    def unread_total(self, request: Request, **kwargs: object) -> Response:
        user = cast('User', request.user)
        msgs = SiteMessageUtil.filter_user_msgs(user.id, has_read=False)
        return Response(data={'total': msgs.count()})

    @action(methods=[PATCH], detail=False, url_path='mark-as-read')
    def mark_as_read(self, request: Request, **kwargs: object) -> Response:
        user = cast('User', request.user)
        s = self.get_serializer(data=request.data)
        s.is_valid(raise_exception=True)
        ids = s.validated_data['ids']
        SiteMessageUtil.mark_msgs_as_read(user.id, ids)
        return Response({'detail': 'ok'})

    @action(methods=[PATCH], detail=False, url_path='mark-as-read-all')
    def mark_as_read_all(self, request: Request, **kwargs: object) -> Response:
        user = cast('User', request.user)
        SiteMessageUtil.mark_msgs_as_read(user.id)
        return Response({'detail': 'ok'})

    @action(methods=[POST], detail=False, permission_classes=[OnlySuperUser,])
    def send(self, request: Request, **kwargs: object) -> Response:
        s = self.get_serializer(data=request.data)
        s.is_valid(raise_exception=True)
        site_msg = SiteMessageUtil.send_msg(**s.validated_data, sender=request.user)
        if site_msg:
            return Response({'detail': 'ok', 'site_msg_id': str(site_msg.id)})
        else:
            return Response({'detail': 'error'})

    @action(methods=[PATCH], detail=True, permission_classes=[OnlySuperUser,])
    def revoke(self, request: Request, **kwargs: object) -> Response:
        msg = get_object_or_404(MessageContent, id=kwargs['pk'])
        msg.revoke_msg()
        return Response({'detail': 'ok'})
