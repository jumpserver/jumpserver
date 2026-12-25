# -*- coding: utf-8 -*-

from functools import cached_property
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import QuerySet
from django.utils.decorators import method_decorator
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema
from rest_framework import generics
from rest_framework.response import Response
from rest_framework.views import APIView

from common.exceptions import JMSException
from common.serializers import EmptySerializer
from common.utils import get_logger
from rbac.permissions import RBACPermission
from users.models import User
from .certificate import CertificatePreviewAPI
from ..ldap_settings import LDAP_TLS_FILES, ldap_settings_lock
from ..ldap_tls import LDAPTLSUtil
from ..models import Setting
from ..serializers import LDAPCertificateClearSerializer, LDAPUserQuerySerializer, LDAPUserSerializer

logger = get_logger(__file__)


class LDAPCertificatePreviewAPI(CertificatePreviewAPI):
    rbac_perms = {'POST': 'settings.change_auth'}


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class LDAPCertificateClearAPI(APIView):
    category = 'ldap'
    serializer_class = LDAPCertificateClearSerializer
    permission_classes = (RBACPermission,)
    rbac_perms = {'POST': 'settings.change_auth'}

    def post(self, request: Any) -> Response:
        serializer = self.serializer_class(data=request.data, context={'category': self.category})
        serializer.is_valid(raise_exception=True)
        field = serializer.validated_data['field']
        with ldap_settings_lock(self.category), transaction.atomic():
            changed, _ = Setting.update_or_create(name=field, value='', encrypted=True, category=self.category)
            tls = LDAPTLSUtil(self.category)
            tls.remove_cert_file(LDAP_TLS_FILES[self.category][field])
            tls.refresh_global_options()
            if not changed:
                from ..signal_handlers import setting_pub_sub
                transaction.on_commit(lambda: setting_pub_sub.publish(field))
        return Response({'cleared': True})


@method_decorator(transaction.non_atomic_requests, name='dispatch')
class LDAPPasswordClearAPI(APIView):
    category = 'ldap'
    serializer_class = EmptySerializer
    permission_classes = (RBACPermission,)
    rbac_perms = {'POST': 'settings.change_auth'}

    def post(self, request):
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        field = f'AUTH_{self.category.upper()}_BIND_PASSWORD'
        with ldap_settings_lock(self.category), transaction.atomic():
            # Deleting the row would reactivate credentials supplied by config.
            Setting.update_or_create(name=field, value='', encrypted=True, category=self.category)
        return Response({f'{field}_CONFIGURED': False})


@extend_schema(parameters=[LDAPUserQuerySerializer])
class LDAPUserListApi(generics.ListAPIView):
    serializer_class = LDAPUserSerializer
    perm_model = Setting
    rbac_perms = {
        'list': 'settings.change_auth'
    }

    @cached_property
    def user_query(self):
        # Keep explicit empty values from being treated as omitted HTML fields.
        query = LDAPUserQuerySerializer(data=self.request.query_params.dict())
        query.is_valid(raise_exception=True)
        return query.validated_data

    def get_queryset(self) -> QuerySet[User] | list[dict[str, Any]]:
        if hasattr(self, 'swagger_fake_view'):
            return User.objects.none()

        category = self.user_query['category']
        server_uri = getattr(settings, f'AUTH_{category.upper()}_SERVER_URI')
        if not (server_uri or '').strip():
            raise JMSException(
                code='ldap_not_configured',
                detail=_('LDAP server is not configured. Please configure it in Authentication settings.'),
            )

        from ..utils.ldap import LDAPCacheUtil, LDAPServerUtil, LDAP_USE_CACHE_FLAGS

        cache_police = self.request.query_params.get('cache_police', True)
        util_class = LDAPCacheUtil if cache_police in LDAP_USE_CACHE_FLAGS else LDAPServerUtil
        try:
            users = util_class(category=category).search(search_value=self.request.query_params.get('search'))
        except Exception as exc:
            logger.exception('Failed to query %s users', category)
            raise JMSException(
                code='ldap_query_failed',
                detail=_('Unable to load LDAP users. Please try again later or contact the administrator.'),
            ) from exc

        if users is None:
            raise JMSException(
                code='ldap_users_not_synchronized',
                detail=_('Users are not synchronized, please click the user synchronization button'),
            )
        return users

    def sort_queryset(self, queryset):
        order_by = self.request.query_params.get('order')
        if not order_by:
            order_by = 'existing'
        if order_by.startswith('-'):
            order_by = order_by.lstrip('-')
            reverse = True
        else:
            reverse = False
        queryset = sorted(queryset, key=lambda x: x.get(order_by, ''), reverse=reverse)
        return queryset

    def filter_queryset(self, queryset):
        if not queryset:
            return queryset
        existing = self.user_query.get('existing')
        # Index usernames once instead of scanning the whole list for each LDAP entry.
        usernames = set(User.objects.all().values_list('username', flat=True))
        results = []
        for user in queryset:
            username = user['username']
            found = username in usernames
            if existing is None or found == existing:
                results.append({**user, 'id': username, 'existing': found})
        return self.sort_queryset(results)
