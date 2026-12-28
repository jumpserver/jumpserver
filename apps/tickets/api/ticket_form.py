from django.db import transaction
from django.utils.functional import cached_property
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status, viewsets
from rest_framework.exceptions import NotFound
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.renderers import JSONRenderer
from rest_framework.request import Request
from rest_framework.response import Response

from common.drf.filters import LookupFilterBackend, SearchFilter
from tickets.models import TicketForm
from tickets.serializers.ticket_form import (
    TicketFormBulkDeleteSerializer, TicketFormDeleteSerializer, TicketFormSerializer, TicketFormSummarySerializer,
    check_form_version, form_organizations,
)


class TicketFormViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    http_method_names = ['get', 'post', 'put', 'delete', 'head', 'options']
    filter_backends = [LookupFilterBackend, SearchFilter]
    filterset_fields = ['name', 'title', 'type']
    search_fields = ['title', 'name']
    page_default_limit = 20

    @cached_property
    def organizations(self):
        return form_organizations(self.request.user)

    def get_serializer_context(self):
        return {**super().get_serializer_context(), 'organizations': self.organizations}

    def get_serializer_class(self) -> type[serializers.BaseSerializer]:
        if self.action == 'destroy':
            return TicketFormDeleteSerializer
        if self.action == 'bulk_destroy':
            return TicketFormBulkDeleteSerializer
        return TicketFormSummarySerializer if self.action == 'list' else TicketFormSerializer

    def get_queryset(self):
        qs = TicketForm.objects.filter(owner=self.request.user, org_id__in=self.organizations)
        if self.action in ('update', 'destroy', 'bulk_destroy'):
            return qs.select_for_update()
        if self.action == 'list':
            params = self.request.query_params
            for field in ('org_id', 'kind'):
                if params.get(field):
                    qs = qs.filter(**{field: params[field]})
            return qs.defer('request_data', 'comment')
        return qs

    def perform_create(self, serializer):
        serializer.save(owner=self.request.user)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        return super().update(request, *args, **kwargs)

    @extend_schema(description=(
        'Send the original date_updated value in the JSON body. '
        'If the form has changed, deletion returns 409 and requires a new confirmation.'
    ))
    @transaction.atomic
    def destroy(self, request: Request, *args: object, **kwargs: object) -> Response:
        return super().destroy(request, *args, **kwargs)

    def perform_destroy(self, instance: TicketForm) -> None:
        serializer = self.get_serializer(data=self.request.data)
        serializer.is_valid(raise_exception=True)
        check_form_version(instance, serializer.validated_data['date_updated'])
        super().perform_destroy(instance)

    @transaction.atomic
    def bulk_destroy(self, request: Request, *args: object, **kwargs: object) -> Response:
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        versions = {item['id']: item['date_updated'] for item in data['forms']}
        forms = self.get_queryset().filter(kind=data['kind'], pk__in=versions)
        forms = forms.only('id', 'date_updated').order_by('pk')
        # Lock the complete selection before checking versions or deleting any rows.
        if len(forms) != len(data['forms']):
            raise NotFound()
        for form in forms:
            check_form_version(form, versions[form.pk])
        forms.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'no-store'
        return response
