from functools import cached_property

from django.db import transaction
from django.db.models import Count, Model, QuerySet
from django.utils.translation import gettext_lazy as _
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import (
    OpenApiExample, OpenApiParameter, OpenApiResponse, extend_schema, extend_schema_view,
)
from rest_framework.decorators import action
from rest_framework.filters import BaseFilterBackend
from rest_framework.generics import get_object_or_404
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import Serializer
from rest_framework.views import APIView
from rest_framework_bulk.mixins import BulkUpdateModelMixin

from common.api.generic import JMSModelViewSet
from common.signals import label_bindings_changed
from orgs.mixins.api import OrgBulkModelViewSet
from orgs.mixins.models import OrgModelMixin
from orgs.utils import current_org
from rbac.models import ContentType
from rbac.serializers import ContentTypeSerializer
from users.models import User
from . import serializers
from .bindings import apply_selection, bound_condition, search_resources, visible_bindings
from .const import label_resource_types
from .models import Label, LabeledResource

__all__ = ['LabelViewSet', 'ContentTypeViewSet']


class ContentTypeViewSet(JMSModelViewSet):
    serializer_class = ContentTypeSerializer
    http_method_names = ['get', 'head', 'options']
    rbac_perms = {
        'resources': 'rbac.view_contenttype',
    }
    page_no_limit = True
    can_labeled_content_type = []
    model = ContentType

    def get_queryset(self):
        return label_resource_types

    @extend_schema(
        summary=_('List resources available for tagging'),
        parameters=[
            OpenApiParameter('id', int, OpenApiParameter.PATH, description=_('Resource type ID.')),
            OpenApiParameter('search', str, description=_('Filter resources by name or address.')),
        ],
        responses=serializers.ContentTypeResourceSerializer(many=True),
    )
    @action(methods=['GET'], detail=True, serializer_class=serializers.ContentTypeResourceSerializer)
    def resources(self, request, *args, **kwargs):
        self.page_default_limit = 100
        content_type = self.get_object()
        model = content_type.model_class()

        if issubclass(model, OrgModelMixin):
            queryset = model.objects.filter(org_id=current_org.id)
        elif hasattr(model, 'get_queryset'):
            queryset = model.get_queryset()
        else:
            queryset = model.objects.all()

        keyword = request.query_params.get('search')
        if keyword:
            queryset = content_type.filter_queryset(queryset, keyword)
        return self.get_paginated_response_from_queryset(queryset)


@extend_schema(parameters=[
    OpenApiParameter('label', OpenApiTypes.UUID, OpenApiParameter.PATH, description=_('Tag ID.')),
    OpenApiParameter(
        'res_type', int, OpenApiParameter.PATH,
        description=_('Resource type ID returned by GET /api/v1/labels/resource-types/.'),
    ),
])
@extend_schema_view(
    list=extend_schema(
        summary=_('List resources bound to a tag'),
        description=_('Without a limit, the default query returns all bound resources as an array.'),
        parameters=[
            OpenApiParameter(
                'bound', str, enum=['0', '1'], default='1',
                description=_('Use 1 for bound resources or 0 for unbound resources.'),
            ),
            OpenApiParameter('search', str, description=_('Filter resources by name or address.')),
            OpenApiParameter('label', exclude=True),
        ],
    ),
    destroy=extend_schema(
        summary=_('Remove a tag from a resource'),
        description=_('Remove the tag binding and preserve the resource and tag.'),
        parameters=[OpenApiParameter('id', str, OpenApiParameter.PATH, description=_('Resource ID.'))],
        responses={204: None},
    ),
)
class LabelContentTypeResourceViewSet(BulkUpdateModelMixin, JMSModelViewSet):
    ordering_fields = ('res_type', 'date_created')

    @property
    def assignment_perms(self) -> tuple[str, ...]:
        ct = self.content_type
        return (f'{ct.app_label}.view_{ct.model}', f'{ct.app_label}.change_{ct.model}',
                'labels.change_labeledresource')

    @cached_property
    def can_assign(self) -> bool:
        user = self.request.user
        return isinstance(user, User) and user.has_perms(self.assignment_perms)

    @property
    def rbac_perms(self) -> dict[str, str | tuple[str, ...]]:
        perms: dict[str, str | tuple[str, ...]] = {'destroy': 'labels.delete_labeledresource'}
        if self.action == 'selection':
            perms['selection'] = self.assignment_perms if self.can_assign else (
                'labels.view_labeledresource', 'labels.delete_labeledresource',
            )
        return perms

    def get_serializer_class(self) -> type[Serializer]:
        # File previews also accept PUT and still use the resource columns.
        if self.action == 'selection':
            return serializers.LabelSelectionSerializer
        if self.action == 'bulk_update':
            return serializers.LabelBindingSerializer
        return serializers.ContentTypeResourceSerializer

    @cached_property
    def content_type(self) -> ContentType:
        return get_object_or_404(label_resource_types.all(), pk=self.kwargs['res_type'])

    @cached_property
    def label(self) -> Label:
        return get_object_or_404(Label, pk=self.kwargs['label'])

    def get_queryset(self) -> QuerySet:
        queryset = LabeledResource.get_resource_queryset(self.content_type)
        if self.action in ('bulk_update', 'selection'):
            return queryset
        bindings = LabeledResource.objects.filter(res_type=self.content_type, label=self.label)
        bound = bound_condition(queryset, bindings)
        if self.request.query_params.get('bound', '1') == '1':
            # Preserve the legacy unpaginated GET contract.
            self.page_no_limit = True
            queryset = queryset.filter(bound)
        else:
            queryset = queryset.exclude(bound)
        keyword = (self.request.query_params.get('search') or '').strip()
        return search_resources(queryset, keyword).order_by('name', 'pk')

    @extend_schema(
        summary=_('Apply a tag selection'),
        description=_(
            'Add or remove up to 1000 explicit resource IDs for this tag and type. '
            'Unlisted resources are unchanged. Removal-only users can only exclude bindings.'
        ),
        request=serializers.LabelSelectionSerializer,
        responses={200: serializers.LabelBindingResultSerializer},
    )
    @action(methods=['patch'], detail=False)
    def selection(self, request: Request, **kwargs: object) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        total = apply_selection(
            self.kwargs['label'], self.content_type, serializer.validated_data, can_assign=self.can_assign,
        )
        return Response({'total': total})

    def perform_destroy(self, instance: Model) -> None:
        binding = get_object_or_404(
            LabeledResource,
            label_id=self.kwargs['label'],
            res_type_id=self.kwargs['res_type'],
            res_id=str(instance.pk),
        )
        binding.delete()
        label_bindings_changed.send(sender=type(instance), instance=binding)

    # The default operation ID includes "bulk", which is hidden from public Swagger.
    @extend_schema(
        operation_id='labels_labels_resource_types_resources_replace',
        summary=_('Replace the resources bound to a tag'),
        description=_(
            'Select the organization that owns the tag. Send the complete list of resource IDs from '
            'GET /api/v1/labels/resource-types/{res_type}/resources/. '
            'Only bindings for this tag and resource type are replaced. '
            'Omitted resources are unbound. An empty array clears all bindings of this type. '
            'Resources and the tag are preserved. GET the same URL to verify the bindings.'
        ),
        request=serializers.LabelBindingSerializer,
        responses={
            200: serializers.LabelBindingResultSerializer,
            400: OpenApiResponse(description=_('Missing or invalid res_ids. Bindings are unchanged.')),
            404: OpenApiResponse(description=_('Tag or resource type not found.')),
        },
        examples=[
            OpenApiExample(
                'Bind an asset', request_only=True, value={'res_ids': ['1be64330-37d9-41f6-97e2-e56ac2d01d0e']},
            ),
            OpenApiExample('Unbind all', request_only=True, value={'res_ids': []}),
            OpenApiExample('One asset', response_only=True, value={'total': 1}),
            OpenApiExample('All unbound', response_only=True, value={'total': 0}),
        ],
    )
    def bulk_update(self, request: Request, *args: object, **kwargs: object) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        res_ids = serializer.validated_data['res_ids']
        with transaction.atomic():
            label = get_object_or_404(Label.objects.select_for_update(), pk=self.kwargs['label'])
            bindings = LabeledResource.objects.filter(res_type=self.content_type, label=label)
            bindings.exclude(res_id__in=res_ids).delete()
            resources = [
                LabeledResource(res_type=self.content_type, res_id=res_id, label=label, org_id=current_org.id)
                for res_id in res_ids
            ]
            LabeledResource.objects.bulk_create(resources, ignore_conflicts=True)
            # One event per replacement, including both add-only and clear-all.
            label_bindings_changed.send(sender=self.content_type.model_class(), instance=label)
        return Response({"total": len(res_ids)})


class LabelViewSet(OrgBulkModelViewSet):
    model = Label
    filterset_fields = ("id", "name", "value")
    search_fields = filterset_fields
    serializer_classes = {
        'default': serializers.LabelSerializer,
        'resource_types': ContentTypeSerializer,
    }
    rbac_perms = {
        'resource_types': 'labels.view_label',
        'keys': 'labels.view_label',
    }

    @action(methods=['GET'], detail=False)
    def keys(self, request, *args, **kwargs):
        queryset = Label.objects.all()
        keyword = request.query_params.get('search')
        if keyword:
            queryset = queryset.filter(name__icontains=keyword)
        keys = queryset.values_list('name', flat=True).distinct()
        return Response(keys)


class LabeledResourceSearchFilter(BaseFilterBackend):
    def filter_queryset(self, request: Request, queryset: QuerySet, view: APIView) -> QuerySet:
        keyword = (request.query_params.get('search') or '').strip().lower()
        if not keyword:
            return queryset
        type_id = request.query_params.get('res_type')
        if type_id:
            kind = get_object_or_404(label_resource_types.all(), pk=type_id)
            rows = LabeledResource.get_resource_queryset(kind)
            matches = search_resources(rows, keyword)
            return visible_bindings(queryset.filter(res_type=kind), matches)
        matched = []
        offset = 0
        batch_size = 10000
        scanned = queryset.select_related('res_type').prefetch_related('resource')
        while True:
            page = scanned[offset:offset + batch_size]
            if not page:
                break
            offset += batch_size
            for instance in page:
                if keyword in str(instance.resource).lower():
                    matched.append(instance.id)
        return queryset.filter(id__in=matched)


@extend_schema_view(
    partial_update=extend_schema(
        summary=_('Update a tag binding'),
        description=_('Use the binding ID in the path. To move the tag to another resource, send its res_id.'),
        examples=[OpenApiExample(
            'Change the bound asset', request_only=True, value={'res_id': '1be64330-37d9-41f6-97e2-e56ac2d01d0e'},
        )],
        responses={
            200: serializers.LabeledResourceSerializer,
            400: OpenApiResponse(description=_('Invalid binding.')),
        },
    ),
    destroy=extend_schema(
        summary=_('Remove a tag binding by its binding ID'),
        description=_('The resource and tag are preserved.'),
        responses={204: None},
    ),
)
class LabeledResourceViewSet(OrgBulkModelViewSet):
    model = LabeledResource
    rbac_perms = {'counts': 'labels.view_labeledresource'}
    filterset_fields = ("label__name", "label__value", "res_type", "res_id", "label")
    search_fields = []
    extra_filter_backends = [LabeledResourceSearchFilter]
    serializer_classes = {
        'default': serializers.LabeledResourceSerializer,
    }
    ordering_fields = ('res_type', 'date_created')

    @extend_schema(
        summary=_('Count tag bindings by resource type'),
        parameters=[OpenApiParameter('label', OpenApiTypes.UUID, required=True)],
        responses=serializers.LabelBindingCountSerializer(many=True),
        filters=False,
    )
    @action(methods=['get'], detail=False, pagination_class=None)
    def counts(self, request: Request, **kwargs: object) -> Response:
        label = get_object_or_404(Label, pk=request.query_params.get('label'))
        counts = dict(
            LabeledResource.objects.filter(label=label).order_by().values('res_type_id')
            .annotate(total=Count('id')).values_list('res_type_id', 'total')
        )
        return Response([
            {'id': kind.pk, 'name': kind.name, 'total': counts[kind.pk]}
            for kind in label_resource_types.all() if kind.pk in counts
        ])

    def perform_destroy(self, instance: LabeledResource) -> None:
        super().perform_destroy(instance)
        label_bindings_changed.send(sender=LabeledResource, instance=instance)

    def get_queryset(self):
        queryset = super().get_queryset()
        queryset = queryset.order_by('res_type')
        return queryset
