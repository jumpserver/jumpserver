from uuid import UUID

from django.conf import settings
from django.core.exceptions import EmptyResultSet
from django.db import connections
from django.db.models import F, QuerySet
from rest_framework.request import Request
from rest_framework.views import APIView

from assets.models import Asset
from assets.pagination import AssetPaginationBase


class GrantedAssetPaginationBase(AssetPaginationBase):
    _user: object

    def init_attrs(self, queryset, request: Request, view=None):
        super().init_attrs(queryset, request, view)
        self._user = view.user


class AllPermedAssetPagination(GrantedAssetPaginationBase):
    unfiltered_count: int | None = None

    def get_schema_operation_parameters(self, view: APIView) -> list[dict]:
        return [
            *super().get_schema_operation_parameters(view),
            {
                'name': 'connectable_protocols', 'in': 'query', 'required': False,
                'description': 'For paginated lists, show enabled assets with any of these comma-separated protocols.',
                'schema': {'type': 'string'},
            },
        ]

    def get_paginated_response_schema(self, schema: dict) -> dict:
        result = super().get_paginated_response_schema(schema)
        result['properties']['unfiltered_count'] = {
            'type': 'integer',
            'description': 'Authorized matches before applying connectable_protocols, when requested.',
        }
        return result

    def paginate_ids(
        self, queryset: QuerySet[Asset], request: Request, supported: QuerySet | None,
    ) -> list[UUID] | None:
        """Count and slice the same authorized rows before loading page details."""
        limit = self.get_limit(request)
        if not limit or connections[queryset.db].vendor != 'postgresql':
            return None
        self.request = request
        self.limit = limit
        self.offset = self.get_offset(request)

        # Both consumers read the same narrow projection. Keeping LIMIT away
        # from the joins prevents a one-row page choosing a nested loop that
        # still has to visit every grant for the count.
        fields = ['id']
        order = 'id'
        ordering = queryset.query.order_by
        if ordering:
            key = ordering[0]
            if not isinstance(key, str) or tuple(ordering[1:]) not in ((), ('pk',)):
                return None
            queryset = queryset.annotate(page_key=F(key.removeprefix('-')))
            fields.append('page_key')
            order = 'page_key DESC, id' if key.startswith('-') else 'page_key, id'
        if supported is not None:
            fields.append('is_active')
        rows = queryset.order_by().values(*fields)
        try:
            sql, params = rows.query.get_compiler(using=queryset.db).as_sql()
        except EmptyResultSet:
            self.count = 0
            if supported is not None:
                self.unfiltered_count = 0
            return []

        # KoKo needs the total before applying connection filters, including
        # when there are no matches or the requested offset is past the end.
        # Only ORM-generated SQL and fixed order clauses enter the statement.
        if supported is not None:
            protocol_sql, protocol_params = supported.query.get_compiler(using=queryset.db).as_sql()
            params = (*params, *protocol_params)
            source = f"""authorized AS ({sql}), matches AS (
                SELECT * FROM authorized WHERE is_active AND id IN ({protocol_sql})
            )"""
            total = '(SELECT COUNT(*) FROM authorized)'
        else:
            source = f'matches AS ({sql})'
            total = 'NULL'
        with connections[queryset.db].cursor() as cursor:
            cursor.execute(f"""
                WITH {source}
                SELECT {total}, (SELECT COUNT(*) FROM matches),
                       ARRAY(SELECT id FROM matches ORDER BY {order} LIMIT %s OFFSET %s)
            """, (*params, limit, self.offset))
            self.unfiltered_count, self.count, ids = cursor.fetchone()
        return ids

    def get_count_from_nodes(self, queryset: QuerySet) -> None:
        return None


class LimitedPermedAssetPagination(AllPermedAssetPagination):
    """Keep the existing page cap for direct grants and favorites."""
    max_limit = settings.MAX_PAGE_SIZE
