# -*- coding: utf-8 -*-
#
from collections import defaultdict
from collections.abc import Sequence
from contextlib import nullcontext
from itertools import chain
from typing import Any, Callable

from django.conf import settings
from django.core.exceptions import FieldDoesNotExist
from django.db import models
from django.db.models.signals import m2m_changed
from rest_framework.generics import get_object_or_404
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.settings import api_settings

from common.drf.filters import (
    IDSpmFilterBackend, CustomFilterBackend, IDInFilterBackend,
    IDNotFilterBackend, LabelFilterBackend
)
from common.utils import get_logger, lazyproperty
from common.utils import is_uuid
from orgs.utils import tmp_to_org, tmp_to_root_org
from .action import RenderToJsonMixin
from .serializer import SerializerMixin

__all__ = [
    'CommonApiMixin', 'PaginatedResponseMixin', 'RelationMixin',
    'ExtraFilterFieldsMixin'
]

logger = get_logger(__name__)


class PaginatedResponseMixin:

    def get_paginated_response_from_queryset(self, queryset):
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)

        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)


class RelationMixin:
    m2m_field = None
    from_field = None
    to_field = None
    to_model = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        assert self.m2m_field is not None, '''
        `m2m_field` should not be `None`
        '''

        self.from_field = self.m2m_field.m2m_field_name()
        self.to_field = self.m2m_field.m2m_reverse_field_name()
        self.to_model = self.m2m_field.related_model
        self.through = getattr(self.m2m_field.model, self.m2m_field.attname).through

    def get_queryset(self):
        # 注意，此处拦截了 `get_queryset` 没有 `super`
        queryset = self.through.objects.all()
        return queryset

    def send_m2m_changed_signal(self, instances, action):
        if not isinstance(instances, list):
            instances = [instances]

        from_to_mapper = defaultdict(list)

        for i in instances:
            to_id = getattr(i, self.to_field).id
            # TODO 优化，不应该每次都查询数据库
            from_obj = getattr(i, self.from_field)
            from_to_mapper[from_obj].append(to_id)

        for from_obj, to_ids in from_to_mapper.items():
            m2m_changed.send(
                sender=self.through, instance=from_obj, action=action,
                reverse=False, model=self.to_model, pk_set=to_ids
            )

    def perform_create(self, serializer):
        instance = serializer.save()
        self.send_m2m_changed_signal(instance, 'post_add')

    def perform_destroy(self, instance):
        instance.delete()
        self.send_m2m_changed_signal(instance, 'post_remove')


class QuerySetMixin:
    action: str
    request: Request
    get_serializer_class: Callable
    get_queryset: Callable
    slug_field = 'name'
    # Views that already load all relations on the filtered queryset can
    # keep the original page, including its annotations and ordering.
    reload_page = True

    def get_object(self):
        pk = self.kwargs.get(self.lookup_url_kwarg or self.lookup_field)
        if not pk or is_uuid(pk) or str(pk).isdigit():
            return super().get_object()

        queryset = self.get_queryset()
        try:
            queryset.model._meta.get_field(self.slug_field)
        except FieldDoesNotExist:
            return super().get_object()

        queryset = self.filter_queryset(queryset)
        obj = get_object_or_404(queryset, **{self.slug_field: pk})
        self.check_object_permissions(self.request, obj)
        return obj

    def limit_queryset_if_no_page(self, queryset):
        if self.request.query_params.get('format') in ['csv', 'xlsx']:
            return queryset[:settings.MAX_LIMIT_PER_PAGE]
        action = getattr(self, 'action', None)
        if action != 'list':
            return queryset

        # 如果分页器有设置 limit，则不限制
        if self.paginator and self.paginator.get_limit(self.request):
            return queryset

        # 如果分页器没有设置 limit，则不限制
        if getattr(self, 'page_no_limit', False):
            return queryset

        if not settings.DEFAULT_PAGE_SIZE:
            return queryset

        return queryset[:settings.DEFAULT_PAGE_SIZE]

    def filter_queryset(self, queryset):
        queryset = super().filter_queryset(queryset)
        if not hasattr(self, 'action'):
            return queryset
        if self.action == 'metadata':
            queryset = queryset.none()
        queryset = self.limit_queryset_if_no_page(queryset)
        queryset = self.setup_eager_loading(queryset)
        return queryset

    def setup_eager_loading(self, queryset, is_paginated=False):
        # OPTIONS metadata only needs the object itself for permission checks.
        # `determine_actions` temporarily changes `action` to update/retrieve,
        # so use the preserved raw action to avoid loading relation data.
        if getattr(self, 'raw_action', None) in ('metadata', 'OPTIONS'):
            return queryset

        is_export_request = self.request.query_params.get('format') in ['csv', 'xlsx']
        no_request_page = self.request.query_params.get('limit') is None
        # 不分页不走一般这个，是因为会消耗多余的 sql 查询, 不如分页的时候查询一次
        if not is_export_request and not is_paginated and not no_request_page:
            return queryset

        serializer_class = self.get_serializer_class()
        if not serializer_class:
            return queryset

        if hasattr(serializer_class, 'setup_eager_loading'):
            queryset = serializer_class.setup_eager_loading(queryset)

        if hasattr(serializer_class, 'setup_eager_labels'):
            queryset = serializer_class.setup_eager_labels(queryset)

        should_attach_counts = is_paginated or getattr(self, 'action', None) == 'list'
        if should_attach_counts and hasattr(serializer_class, 'attach_relation_counts'):
            queryset = serializer_class.attach_relation_counts(queryset)
        return queryset

    @staticmethod
    def _preserve_queryset_annotations(
        queryset: Any,
        original_page: Sequence[models.Model],
        refreshed_page: Sequence[models.Model],
    ) -> None:
        query = getattr(queryset, 'query', None)
        raw_annotations: dict[str, Any] | None = getattr(query, 'annotations', None)
        if not raw_annotations:
            return
        annotations = tuple(raw_annotations)
        original_by_pk = {str(obj.pk): obj for obj in original_page}
        for obj in refreshed_page:
            original = original_by_pk.get(str(obj.pk))
            if original is None:
                continue
            for alias in annotations:
                if alias in original.__dict__ and alias not in obj.__dict__:
                    setattr(obj, alias, original.__dict__[alias])

    def paginate_queryset(self, queryset: Any) -> list[Any] | None:
        page = super().paginate_queryset(queryset)
        model = getattr(queryset, 'model', None)
        if not self.reload_page or not model or hasattr(queryset, 'custom'):
            return page

        serializer_class = self.get_serializer_class()
        if page and serializer_class and isinstance(page[0], models.Model):
            original_page = page
            # 必须要返回 ids，用于排序
            refreshed_queryset, ids = self._get_page_again(page, model)
            page = self.setup_eager_loading(refreshed_queryset, is_paginated=True)
            page_mapper = {str(obj.id): obj for obj in page}
            page = [page_mapper[_id] for _id in ids if _id in page_mapper]
            self._preserve_queryset_annotations(queryset, original_page, page)
        return page

    def _get_page_again(self, page, model):
        """
        因为 setup_eager_loading 需要是 queryset 结构, 所以必须要重新构造
        """
        id_org_mapper = {str(obj.id): getattr(obj, 'org_id', None) for obj in page}
        ids = list(id_org_mapper.keys())
        org_ids = list(set(id_org_mapper.values()) - {None})

        if not org_ids:
            context = nullcontext()
        elif len(org_ids) == 1:
            context = tmp_to_org(org_ids[0])
        else:
            context = tmp_to_root_org()

        with context:
            page = model.objects.filter(id__in=ids)
        return page, ids


class ExtraFilterFieldsMixin:
    """
    额外的 api filter
    """
    default_added_filters = (
        CustomFilterBackend, IDSpmFilterBackend, IDInFilterBackend,
        IDNotFilterBackend, LabelFilterBackend
    )
    filter_backends = api_settings.DEFAULT_FILTER_BACKENDS
    extra_filter_fields = []
    extra_filter_backends = []

    def set_compatible_fields(self):
        """
        兼容老的 filter_fields
        """
        if not hasattr(self, 'filter_fields') and hasattr(self, 'filterset_fields'):
            self.filter_fields = self.filterset_fields

    def get_filter_backends(self):
        self.set_compatible_fields()
        if self.filter_backends != self.__class__.filter_backends:
            return self.filter_backends
        backends = list(chain(
            self.filter_backends,
            self.default_added_filters,
            self.extra_filter_backends,
        ))
        return backends

    def filter_queryset(self, queryset):
        for backend in self.get_filter_backends():
            queryset = backend().filter_queryset(self.request, queryset, self)
        return queryset


class OrderingFielderFieldsMixin:
    """
    额外的 api ordering
    """
    ordering_fields = None
    extra_ordering_fields = []

    @lazyproperty
    def ordering_fields(self):
        return self._get_ordering_fields()

    def _get_ordering_fields(self):
        if isinstance(self.__class__.ordering_fields, (list, tuple)):
            return self.__class__.ordering_fields

        try:
            valid_fields = self.get_valid_ordering_fields()
        except Exception as e:
            logger.debug('get_valid_ordering_fields error: %s, pass' % e)
            # 这里千万不要这么用，会让 logging 重复，至于为什么，我也不知道
            # logging.debug('get_valid_ordering_fields error: %s' % e)
            valid_fields = []

        fields = list(chain(
            valid_fields,
            self.extra_ordering_fields
        ))
        return fields

    def get_valid_ordering_fields(self):
        model = getattr(self, 'model', None)
        if model is None:
            queryset = getattr(self, 'queryset', None)
            # A truthiness check evaluates the entire queryset. OPTIONS only
            # needs the model schema, even when the table contains no records.
            if queryset is None:
                queryset = self.get_queryset()
            model = getattr(queryset, 'model', None)

        if not model:
            return []

        excludes_fields = (
            models.UUIDField, models.Model, models.ForeignKey,
            models.FileField, models.JSONField, models.ManyToManyField,
            models.DurationField,
        )
        valid_fields = []
        for field in model._meta.fields:
            if isinstance(field, excludes_fields):
                continue
            valid_fields.append(field.name)
        return valid_fields


class CommonApiMixin(
    SerializerMixin, QuerySetMixin, ExtraFilterFieldsMixin,
    OrderingFielderFieldsMixin, RenderToJsonMixin, PaginatedResponseMixin
):
    def setup_eager_loading(self, queryset: models.QuerySet, is_paginated: bool = False) -> models.QuerySet | list:
        # An option projection needs the list's filters, but no serializer relations or counts.
        if getattr(self, 'project_options', False):
            return queryset
        # A directly paged list has no second query on which to load relations.
        if not self.reload_page and self.action == 'list' and 'limit' in self.request.query_params:
            is_paginated = True
        return super().setup_eager_loading(queryset, is_paginated=is_paginated)

    def is_swagger_request(self):
        return getattr(self, 'swagger_fake_view', False) or \
            getattr(self, 'raw_action', '') == 'metadata'
