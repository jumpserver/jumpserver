"""Three-level label tree shared by assets, accounts and permission rules."""
import base64
from collections import defaultdict
from functools import cached_property
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.db import connections
from django.db.models import (
    Case, Count, Exists, F, FilteredRelation, Max, Min, OuterRef, Q, QuerySet, UUIDField, Value, When,
)
from django.db.models.functions import Cast, Replace
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.filters import BaseFilterBackend
from rest_framework.generics import GenericAPIView
from rest_framework.request import Request

from labels.mixins import LabeledMixin
from labels.models import Label, LabeledResource
from orgs.utils import current_org
from .list_tree import ListTreeQuerySerializer, list_tree_page


LABEL_ROOT = 'LABEL_ROOT'
KEY_PREFIX = 'LABEL_KEY_'


def _encode(value: str) -> str:
    return base64.urlsafe_b64encode(value.encode()).decode().rstrip('=')


class LabelTreeQuerySerializer(ListTreeQuerySerializer):
    tree_view = serializers.ChoiceField(choices=('labels',))
    tree_filtered = serializers.BooleanField(default=False)
    tree_show_all_labels = serializers.BooleanField(default=False)
    tree_include_untagged = serializers.BooleanField(default=False)
    tree_focus = serializers.CharField(required=False, max_length=64, trim_whitespace=False, allow_blank=True)
    tree_parent_type = serializers.ChoiceField(choices=('label_root', 'label_key'), required=False)
    tree_parent = serializers.CharField(required=False, max_length=360)

    def validate_tree_parent(self, value: str) -> str | None:
        # An omitted parent requests the root. An explicit root requests keys.
        if value == LABEL_ROOT:
            return None
        if value.startswith(KEY_PREFIX):
            encoded = value[len(KEY_PREFIX):]
            try:
                key = base64.urlsafe_b64decode(encoded + '===').decode()
            except ValueError:
                key = ''
            if key and len(key) <= 64 and '\x00' not in key and _encode(key) == encoded:
                return key
        raise serializers.ValidationError(_('Invalid label parent.'))


def _label_content_type(rows: QuerySet) -> ContentType:
    # Typed assets share the base Asset's content type.
    model = rows.model
    if not issubclass(model, LabeledMixin):
        raise serializers.ValidationError({'tree_view': 'labels'})
    label_model = model.label_model()
    if label_model == 'self':
        label_model = model
    return ContentType.objects.get_for_model(label_model)


def _resource_id(rows: QuerySet, field: str) -> Cast | Replace:
    # Use the same UUID identity for list membership and distinct counts.
    # Convert bindings, keeping the resource's indexed primary key intact.
    if connections[rows.db].features.has_native_uuid_field:
        return Cast(field, UUIDField())
    return Replace(field, Value('-'), Value(''))


def _label_links(rows: QuerySet) -> QuerySet[LabeledResource]:
    return LabeledResource.objects.filter(
        res_type=_label_content_type(rows), label__org_id=F('org_id'),
    ).annotate(_resource=_resource_id(rows, 'res_id'))


def _untagged_rows(rows: QuerySet) -> QuerySet:
    links = _label_links(rows).filter(org_id=OuterRef('org_id'), _resource=OuterRef('pk'))
    return rows.filter(~Exists(links))


class LabelTreeFilterBackend(BaseFilterBackend):
    """Keep the tree selection separate from the list's labels search syntax."""

    def filter_queryset(self, request: Request, queryset: QuerySet, view: GenericAPIView) -> QuerySet:
        if 'labels' not in getattr(view, 'tree_views', ()):
            return queryset
        params = request.query_params
        if params.get('untagged') == '1':
            if 'label_key' in params or 'label_value' in params:
                return queryset.none()
            return _untagged_rows(queryset)
        if 'label_key' not in params and 'label_value' not in params:
            return queryset
        key = params.get('label_key', '')
        value = params.get('label_value', '')
        if not key or any(len(part) > 64 or '\x00' in part for part in (key, value)):
            return queryset.none()
        links = _label_links(queryset).filter(
            label__name=key, org_id=OuterRef('org_id'), _resource=OuterRef('pk'),
        )
        if 'label_value' in params:
            links = links.filter(label__value=value)
        return queryset.filter(Exists(links))


def _node(
        count: int, key: str | None = None, value: str | None = None, *,
        opened: bool = False, untagged: bool = False, color: str = '',
) -> dict:
    data = {}
    if untagged:
        node_id, parent, name, kind = 'LABEL_UNTAGGED', LABEL_ROOT, 'Untagged', 'label_untagged'
    elif key is None:
        node_id, parent, name, kind = LABEL_ROOT, '', str(current_org.name), 'label_root'
    else:
        data['key'] = key
        key_id = KEY_PREFIX + _encode(key)
        if value is None:
            node_id, parent, name, kind = key_id, LABEL_ROOT, key, 'label_key'
        else:
            data['value'] = value
            data['color'] = color
            node_id, parent, name, kind = f'{key_id}.{_encode(value)}', key_id, value, 'label_value'
    expandable = kind in ('label_root', 'label_key')
    return {
        'id': node_id, 'pId': parent, 'name': name, 'open': opened, 'assets_amount': count,
        'hasChildren': expandable, 'isParent': expandable,
        'meta': {'type': kind, 'data': data},
    }


def _value_node(key: str, row: dict[str, Any]) -> dict:
    # A merged key/value must not pick a color from just one organization.
    color = row['min_color'] if row['min_color'] == row['max_color'] else ''
    return _node(row['total'], key, row['value'], color=color)


class LabelListTree:
    def __init__(self, queryset: QuerySet, options: dict[str, Any]) -> None:
        self.rows = queryset.order_by()
        self.links = _label_links(queryset).filter(Exists(self.rows.filter(
            org_id=OuterRef('org_id'), pk=OuterRef('_resource'),
        )))
        self.filtered = options['tree_filtered']
        self.show_all = options.get('tree_show_all_labels', False)
        self.offset = options['tree_offset']
        self.limit = options['tree_limit']
        self.keyword = options['tree_search']
        self.include_untagged = options.get('tree_include_untagged', False)
        self.focus = options.get('tree_focus')
        self.has_parent = 'tree_parent' in options
        self.parent_key = options.get('tree_parent')
        if self.show_all:
            # Keep unused labels via a left join. Restrict the join to this
            # resource type so an account tree never scans all asset bindings.
            self.labels = Label.objects.alias(
                bindings=FilteredRelation(
                    'labeled_resources', condition=Q(labeled_resources__res_type=_label_content_type(queryset)),
                )
            )
            self.amount = Count(
                _resource_id(queryset, 'bindings__res_id'), distinct=True,
                filter=Q(bindings__pk__in=self.links.order_by().values('pk')),
            )
        else:
            self.labels = self.links.annotate(name=F('label__name'), value=F('label__value'), color=F('label__color'))
            self.amount = Count('_resource', distinct=True)

    def _value_counts(self, labels: QuerySet, *fields: str) -> QuerySet:
        return labels.values(*fields, 'value').annotate(
            total=self.amount, min_color=Min('color'), max_color=Max('color'),
        )

    @cached_property
    def resource_count(self) -> int:
        return self.rows.values('pk').aggregate(total=Count('pk', distinct=True))['total']

    def root(self) -> dict:
        # Selecting the root clears the label restriction, including untagged rows.
        return _node(self.resource_count, opened=True)

    def render(self) -> dict:
        if self.keyword:
            return self.search()
        if self.has_parent:
            return self.children(self.parent_key)
        if self.filtered and not self.show_all and not self.resource_count:
            return {'results': []}
        return {'results': [self.root()]}

    def untagged_node(self) -> dict | None:
        # Count each visible resource once, even when it has several labels.
        tagged = self.links.aggregate(total=Count('_resource', distinct=True))['total']
        total = self.resource_count - tagged
        return _node(total, untagged=True) if total > 0 else None

    def children(self, key: str | None) -> dict:
        field = 'name' if key is None else 'value'
        if key is None:
            counts = self.labels.values('name').annotate(total=self.amount)
        else:
            counts = self._value_counts(self.labels.filter(name=key))
        counts = counts.order_by(field)
        if self.focus:
            # Restore a deep link without fetching all preceding pages.
            counts = counts.order_by(Case(When(**{field: self.focus}, then=0), default=1), field)
        rows = []
        start = self.offset
        if key is None:
            # The pinned leaf occupies one slot before the paginated label keys.
            if start:
                if _untagged_rows(self.rows).exists():
                    start -= 1
            elif untagged := self.untagged_node():
                rows.append(untagged)
        stop = start + self.limit + 1 - len(rows)
        for row in counts[start:stop]:
            if key is None:
                rows.append(_node(row['total'], row[field]))
            else:
                rows.append(_value_node(key, row))
        return list_tree_page(rows, self.offset, self.limit, presliced=True)

    def search(self) -> dict:
        matching = self.labels.filter(
            Q(name__icontains=self.keyword) | Q(value__icontains=self.keyword)
        )
        pairs = self._value_counts(matching, 'name').order_by('name', 'value')
        # The UI matches the localized label, independently of real tag names.
        untagged = self.untagged_node() if self.include_untagged else None
        value_limit = self.limit - int(untagged is not None)
        page = list(pairs[:value_limit + 1])
        if not page and not untagged:
            return {'results': []}

        # A key can have many matching values on the same resource. Count the
        # whole key independently so its count always matches a click on it.
        groups: dict[str, list[dict]] = defaultdict(list)
        for row in page[:value_limit]:
            name = row['name']
            groups[name].append(_value_node(name, row))
        links = self.links.filter(label__name__in=groups.keys())
        counts = dict(links.values_list('label__name').annotate(total=Count('_resource', distinct=True)))
        rows = [self.root()]
        if untagged:
            rows.append(untagged)
        for name, children in groups.items():
            if self.show_all or name in counts:
                rows.append(_node(counts.get(name, 0), name, opened=True))
                rows.extend(children)
        return {'results': rows, 'truncated': len(page) > value_limit, 'limit': self.limit}
