from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from common.permissions import IsValidUser
from orgs.utils import tmp_to_root_org
from ...models import AssetPermission

__all__ = ['UserAuthorizationExpiryApi']


class UserAuthorizationExpiryApi(APIView):
    permission_classes = (IsValidUser,)

    def get(self, request: Request, *args: object, **kwargs: object) -> Response:
        user = request.user
        now = timezone.now()
        org_ids = list(user.orgs.values_list('id', flat=True))
        group_ids = list(user.groups.values_list('id', flat=True))
        permission = None
        if org_ids:
            with tmp_to_root_org():
                permission = (
                    AssetPermission.objects
                    .valid()
                    .filter(org_id__in=org_ids)
                    .filter(Q(users=user) | Q(user_groups__id__in=group_ids))
                    .order_by('date_expired', 'id')
                    .values('date_expired', 'name')
                    .first()
                )
        return Response({
            'expires_at': permission['date_expired'].isoformat() if permission else None,
            'permission_name': permission['name'] if permission else None,
            'warning_minutes': settings.SECURITY_ASSET_PERMISSION_EXPIRE_WARNING_MINUTES,
            'server_time': now.isoformat(),
        })
