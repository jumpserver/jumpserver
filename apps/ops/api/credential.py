"""Credentials and variable sets of a workspace.

Workspace roles: view lists them (never their secret values), edit manages them. Using
them is part of running a template that binds them, so the run role needs no access.
"""
from typing import Any, Iterable, cast

from django.db.models import ProtectedError, RestrictedError
from django.utils.translation import gettext
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework_bulk.mixins import BulkDestroyModelMixin

from common.api.generic import JMSModelViewSet
from rbac.permissions import RBACPermission
from users.models import User
from workspaces.utils import get_request_workspace
from ..credentials import kinds_metadata
from ..models import Credential, VariableSet
from ..serializers.credential import CredentialSerializer, VariableSetSerializer
from ..workspace_scope import WorkspaceResourcePermission, workspace_scope_q

__all__ = ['CredentialViewSet', 'VariableSetViewSet']


class BoundResourceViewSetMixin:
    """Resources referenced by a job, inventory or project must be unbound before deletion."""

    def check_unbound(self, instances: Iterable[Any]) -> None:
        names = []
        for instance in instances:
            jobs = list(instance.job_templates.values_list('name', flat=True)[:5])
            if hasattr(instance, 'inventories'):
                jobs += list(instance.inventories.values_list('name', flat=True)[:5])
            # Git projects that sync with a credential.
            if hasattr(instance, 'git_projects'):
                jobs += list(instance.git_projects.values_list('name', flat=True)[:5])
            if jobs:
                names.append(gettext('{name} (used by {jobs})').format(name=instance.name, jobs=', '.join(jobs)))
        if names:
            raise ValidationError({'detail': gettext(
                'Remove these references before deleting: {names}').format(names='; '.join(names))})

    def perform_destroy(self, instance) -> None:
        self.check_unbound([instance])
        try:
            instance.delete()
        except (ProtectedError, RestrictedError):
            self.check_unbound([instance])
            raise

    def perform_bulk_destroy(self, objects) -> None:
        objects = list(objects)
        self.check_unbound(objects)
        for instance in objects:
            instance.delete()

    def allow_bulk_destroy(self, qs, filtered):
        for obj in filtered:
            self.check_object_permissions(self.request, obj)  # type: ignore[attr-defined]
        return True

    def get_queryset(self):
        queryset = super().get_queryset()  # type: ignore[misc]
        if getattr(self, 'swagger_fake_view', False):
            return queryset.none()
        request = cast(Request, self.request)  # type: ignore[attr-defined]
        user = cast(User, request.user)
        workspace = get_request_workspace(request)
        return queryset.filter(workspace_scope_q(workspace, user))


class CredentialViewSet(BoundResourceViewSetMixin, BulkDestroyModelMixin, JMSModelViewSet):
    queryset = Credential.objects.all()
    serializer_class = CredentialSerializer
    permission_classes = (RBACPermission, WorkspaceResourcePermission)
    search_fields = ('name', 'group', 'comment')
    filterset_fields = ('id', 'name', 'group', 'kind')
    ordering_fields = ('name', 'kind', 'date_created', 'date_updated')  # pyright: ignore[reportAssignmentType]
    rbac_perms = {'kinds': 'ops.view_credential'}

    @action(methods=['get'], detail=False, url_path='kinds')
    def kinds(self, request: Request, *args, **kwargs) -> Response:
        """The kinds of credentials: their fields and default injectors."""
        return Response(kinds_metadata(), status=status.HTTP_200_OK)


class VariableSetViewSet(BoundResourceViewSetMixin, BulkDestroyModelMixin, JMSModelViewSet):
    queryset = VariableSet.objects.all()
    serializer_class = VariableSetSerializer
    permission_classes = (RBACPermission, WorkspaceResourcePermission)
    search_fields = ('name', 'group', 'comment')
    filterset_fields = ('id', 'name', 'group')
    ordering_fields = ('name', 'date_created', 'date_updated')  # pyright: ignore[reportAssignmentType]
