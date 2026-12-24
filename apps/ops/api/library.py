from typing import Any, cast

from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from django.utils.translation import gettext_lazy as _
from rest_framework import mixins, status
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer

from common.api.generic import JMSGenericViewSet
from common.permissions import IsValidUser
from ops.const import LibraryResourceType
from ops.library import copy_library_item, copy_permissions, library_file, publish_library_item
from ops.models import JobTemplate, LibraryItem, Project, Script
from ops.serializers.library import (
    LibraryCopyResultSerializer, LibraryCopySerializer, LibraryFileSerializer, LibraryItemSerializer,
    LibraryPublishSerializer,
)
from ops.workspace_scope import has_resource_perm
from workspaces.const import WorkspaceAction
from workspaces.utils import check_workspace_perm, get_request_workspace
from users.models import User

__all__ = ['LibraryItemViewSet']

WRITE_PERMS = {
    'create': 'ops.add_libraryitem',
    'partial_update': 'ops.change_libraryitem',
    'update': 'ops.change_libraryitem',
    'destroy': 'ops.delete_libraryitem',
}
RESOURCE_MODELS: dict[str, type] = {
    LibraryResourceType.script: Script,
    LibraryResourceType.project: Project,
    LibraryResourceType.job_template: JobTemplate,
}


def _copied(resource: Any) -> dict[str, Any]:
    resource_type = {Script: 'script', Project: 'project', JobTemplate: 'job_template'}[type(resource)]
    return {'id': str(resource.id), 'resource_type': resource_type, 'name': resource.name}


class LibraryItemViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin, mixins.DestroyModelMixin,
    JMSGenericViewSet,
):
    """The template market. Everyone can browse and copy; system administrators publish."""
    queryset = LibraryItem.objects.select_related('publisher')
    serializer_class = LibraryItemSerializer
    permission_classes = (IsValidUser,)
    search_fields = ('name', 'comment')
    filterset_fields = ('resource_type',)

    def get_serializer_class(self) -> type[BaseSerializer]:
        if self.action == 'create':
            return LibraryPublishSerializer
        if self.action == 'copy':
            return LibraryCopySerializer
        if self.action == 'file':
            return LibraryFileSerializer
        return super().get_serializer_class()

    def check_permissions(self, request: Request) -> None:
        super().check_permissions(request)
        perm = WRITE_PERMS.get(self.action or '')
        if perm and not cast(User, request.user).has_perm(perm):
            self.permission_denied(request)

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        resource = get_object_or_404(RESOURCE_MODELS[data['resource_type']], id=data['resource_id'])
        user = cast(User, request.user)
        if not has_resource_perm(resource, user, WorkspaceAction.view):
            raise PermissionDenied(_('You cannot read this template'))
        item = publish_library_item(
            resource, publisher=user, revision=data.get('revision'), name=data.get('name', ''),
            comment=data.get('comment', ''),
        )
        return Response(LibraryItemSerializer(item, context=self.get_serializer_context()).data, status=201)

    @extend_schema(responses={201: LibraryCopyResultSerializer})
    @action(methods=['post'], detail=True)
    def copy(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Copy the item into the request workspace; job templates bring their script or project along."""
        item = self.get_object()
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = cast(User, request.user)
        if not user.has_perms(copy_permissions(item)):
            raise PermissionDenied(_('You do not have permission to create this kind of resource'))
        workspace = get_request_workspace(request)
        check_workspace_perm(workspace, user, WorkspaceAction.edit)
        result = copy_library_item(item, workspace, user, serializer.validated_data.get('name', ''))
        data = {**_copied(result.resource), 'dependencies': [_copied(d) for d in result.dependencies]}
        return Response(LibraryCopyResultSerializer(data).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        parameters=[OpenApiParameter('path', str, required=True, description='One of the files of the item')],
        responses=LibraryFileSerializer,
    )
    @action(methods=['get'], detail=True)
    def file(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """A file of the project snapshot (`?path=`, one of the item's files)."""
        item = self.get_object()
        return Response(LibraryFileSerializer(library_file(item, request.query_params.get('path', ''))).data)
