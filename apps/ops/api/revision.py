"""Publish, list, compare and revert revisions of scripts, projects and job templates."""
from typing import TYPE_CHECKING, Any, cast

from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from django.utils.translation import gettext_lazy as _
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from users.models import User
from workspaces.const import WorkspaceAction
from ..revisions import diff_revisions, get_revision, publish, revert_draft, revisions_of
from ..serializers.revision import (
    PublishSerializer, ResourceRevisionDetailSerializer, ResourceRevisionSerializer, RevertDraftSerializer,
)

__all__ = ['RevisionViewSetMixin', 'revision_rbac_perms']


def revision_rbac_perms(model_name: str) -> dict[str, str]:
    view, change = f'ops.view_{model_name}', f'ops.change_{model_name}'
    return {
        'publish': change, 'revert_draft': change,
        'revisions': view, 'revision': view, 'diff': view,
    }


class RevisionViewSetMixin:
    """Revision actions; the workspace roles are edit for publish and revert, view for the rest."""
    workspace_actions = {
        'publish': WorkspaceAction.edit, 'revert_draft': WorkspaceAction.edit,
        'revisions': WorkspaceAction.view, 'revision': WorkspaceAction.view, 'diff': WorkspaceAction.view,
    }
    if TYPE_CHECKING:
        request: Request

        def get_object(self) -> Any: ...

        def paginate_queryset(self, queryset: Any) -> Any: ...

        def get_paginated_response(self, data: Any) -> Response: ...

        def get_serializer_context(self) -> dict: ...

    def check_revisioned(self, resource: Any) -> None:
        if not getattr(resource, 'is_revisioned', True):
            raise ValidationError({'revision': _('Quick commands and file transfers have no revisions')})

    def check_draft_editable(self, resource: Any) -> None:
        if getattr(resource, 'is_git', False):
            raise ValidationError({'detail': _('Git projects are published by syncing, not by hand')})

    @extend_schema(request=PublishSerializer, responses={201: ResourceRevisionSerializer, 200: ResourceRevisionSerializer})
    @action(methods=['post'], detail=True, url_path='publish')
    def publish(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Publish the draft as a new revision; returns the latest revision if nothing changed."""
        resource = self.get_object()
        self.check_revisioned(resource)
        self.check_draft_editable(resource)
        serializer = PublishSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        revision, created = publish(resource, cast(User, request.user), serializer.validated_data['changelog'])
        data = ResourceRevisionSerializer(revision, context=self.get_serializer_context()).data
        return Response(data, status=201 if created else 200)

    @extend_schema(responses=ResourceRevisionSerializer(many=True))
    @action(methods=['get'], detail=True, url_path='revisions')
    def revisions(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Published revisions, newest first."""
        resource = self.get_object()
        queryset = revisions_of(resource).select_related('creator').order_by('-version')
        page = self.paginate_queryset(queryset)
        context = self.get_serializer_context()
        if page is not None:
            return self.get_paginated_response(ResourceRevisionSerializer(page, many=True, context=context).data)
        return Response(ResourceRevisionSerializer(queryset, many=True, context=context).data)

    @extend_schema(responses=ResourceRevisionDetailSerializer)
    @action(methods=['get'], detail=True, url_path=r'revisions/(?P<version>\d+|latest)')
    def revision(self, request: Request, *args: Any, version: str = '', **kwargs: Any) -> Response:
        """A published revision with its content."""
        revision = get_revision(self.get_object(), version)
        if revision is None:
            raise NotFound()
        return Response(ResourceRevisionDetailSerializer(revision, context=self.get_serializer_context()).data)

    @extend_schema(
        parameters=[
            OpenApiParameter('from', str, description='A version number, or `draft`; the latest revision by default'),
            OpenApiParameter('to', str, description='A version number, or `draft` (the default)'),
        ],
        responses=OpenApiTypes.OBJECT,
    )
    @action(methods=['get'], detail=True, url_path='diff')
    def diff(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Changed fields between two revisions or a revision and the draft; projects also
        list changed files, with unified diffs of text files (bounded)."""
        resource = self.get_object()
        self.check_revisioned(resource)
        params = request.query_params
        return Response(diff_revisions(resource, params.get('from'), params.get('to')))

    @extend_schema(request=RevertDraftSerializer, responses=ResourceRevisionSerializer)
    @action(methods=['post'], detail=True, url_path='revert-draft')
    def revert_draft(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        """Discard the draft: replace it with the content of a revision (the latest by default)."""
        resource = self.get_object()
        self.check_revisioned(resource)
        self.check_draft_editable(resource)
        serializer = RevertDraftSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        revision = get_revision(resource, serializer.validated_data.get('version'))
        if revision is None:
            raise ValidationError({'version': _('This revision does not exist')})
        revert_draft(resource, revision, cast(User, request.user))
        return Response(ResourceRevisionSerializer(revision, context=self.get_serializer_context()).data)
