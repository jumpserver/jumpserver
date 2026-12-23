from functools import cached_property

from django.db import IntegrityError, transaction
from django.db.models import Q, QuerySet
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.viewsets import ModelViewSet

from common.permissions import IsValidUser
from common.utils.http import is_true
from rbac.models import RoleBinding
from users.models import User
from ..const import Scope
from ..models import ChenFavorite
from ..serializers.chen_favorite import ChenFavoriteSerializer

__all__ = ['ChenFavoriteViewSet']


class ChenFavoriteViewSet(ModelViewSet):
    permission_classes = (IsValidUser,)
    serializer_class = ChenFavoriteSerializer
    filter_backends = ()
    page_default_limit = 10
    page_max_limit = 100

    @cached_property
    def org_id(self) -> str:
        org = getattr(self.request, 'current_org', None)
        # The workbench can include the virtual “All organizations” entry.
        if org is None or org.is_root():
            raise PermissionDenied()
        allowed = RoleBinding.get_user_has_the_perm_orgs('rbac.view_workbench', self.request.user)
        if not any(str(item.id) == str(org.id) for item in allowed):
            raise PermissionDenied()
        return str(org.id)

    def get_queryset(self) -> QuerySet[ChenFavorite]:
        if getattr(self, 'swagger_fake_view', False):
            return ChenFavorite.objects.none()
        params = self.request.query_params
        user = self.request.user
        module = params.get('module')
        favorites = ChenFavorite.objects.all()
        if 'name' in params:
            favorites = favorites.filter(name=params['name'])

        if module == ChenFavorite.Module.mongodb_filter:
            return favorites.filter(
                org_id=self.org_id, module=module, creator=user, scope=Scope.private,
            ).order_by('-date_created', '-id')

        if module:
            favorites = favorites.filter(module=module)
        else:
            favorites = favorites.exclude(module=ChenFavorite.Module.mongodb_filter)

        organizations = Q(org_id=self.org_id)
        if isinstance(user, User) and user.has_perm('ops.view_script'):
            organizations |= Q(org_id__isnull=True)
        if 'is_legacy' in params:
            favorites = favorites.filter(org_id__isnull=is_true(params['is_legacy']))

        visible = Q(creator=user)
        if self.action in ('list', 'retrieve') and not is_true(params.get('only_mine')):
            visible |= Q(scope=Scope.public)
        return favorites.filter(organizations, visible).order_by('-date_updated', '-id')

    def perform_create(self, serializer: ChenFavoriteSerializer) -> None:
        module = serializer.validated_data['module']
        if self.request.query_params.get('module', module) != module:
            raise ValidationError({'module': _('The requested module does not match the favorite.')})
        self._save_favorite(serializer)

    def perform_update(self, serializer: ChenFavoriteSerializer) -> None:
        self._save_favorite(serializer)

    def _save_favorite(self, serializer: ChenFavoriteSerializer) -> None:
        try:
            with transaction.atomic():
                serializer.save(creator=self.request.user, org_id=self.org_id)
        except IntegrityError:
            name = serializer.validated_data.get('name')
            if name and ChenFavorite.objects.filter(
                org_id=self.org_id, creator=self.request.user, sql_name=name,
            ).exists():
                raise ValidationError({'name': _('A SQL favorite with this name already exists.')})
            raise
