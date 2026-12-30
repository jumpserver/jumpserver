from typing import NotRequired, TypedDict
from uuid import UUID

from django.db.models import Case, When
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from jumpserver.search import SEARCH_RESOURCES, is_resource_id, quoted_search_phrase
from users.models import User


class SearchResult(TypedDict):
    id: UUID
    name: str
    model: str
    model_label: str
    content: str
    can_connect: NotRequired[bool]
    workbench_only: NotRequired[bool]


class GlobalSearchView(APIView):
    permission_classes = [IsAuthenticated]
    per_model_limit = 5
    selected_model_limit = 10
    recent_limit = 10

    def recent_ids(self, request: Request) -> dict[str, dict[UUID, int]]:
        """Group recent destinations for one query per type, retaining their original order."""
        recent: dict[str, dict[UUID, int]] = {}
        for index, item in enumerate(request.query_params.getlist('recent')[:self.recent_limit]):
            model, _, raw_id = item.partition(':')
            try:
                pk = UUID(raw_id)
            except ValueError:
                continue
            recent.setdefault(model, {}).setdefault(pk, index)
        return recent

    def get(self, request: Request) -> Response:
        if not isinstance(request.user, User):
            raise PermissionDenied
        keyword = request.query_params.get('q', '').replace('\x00', '').strip()
        rank_by_text = bool(keyword) and not is_resource_id(keyword)
        rank_keyword = quoted_search_phrase(keyword) or keyword
        selected = request.query_params.getlist('model')
        filters = request.query_params.getlist('filter')
        limit = self.selected_model_limit if selected else self.per_model_limit
        with_counts = request.query_params.get('with_counts') == '1'
        sample_size = limit + 1 if with_counts else limit
        recent = {} if keyword or filters else self.recent_ids(request)
        results: list[tuple[int, SearchResult]] = []
        counts: dict[str, int] = {}

        for definition in SEARCH_RESOURCES:
            model = definition.model
            model_name = model.__name__
            # Field filters require exactly one explicit resource type.
            if (selected or filters) and selected != [model_name]:
                continue
            ids = recent.get(model_name, {})
            if not keyword and not filters and not ids:
                continue
            resource = definition.for_user(request.user)
            if resource is None:
                continue
            try:
                queryset = resource.filter_queryset(resource.get_queryset(), keyword, filters)
            except ValueError:
                # An invalid condition produces no matches, never an unfiltered preview.
                continue
            columns = resource.columns
            if rank_by_text:
                rank_order = Case(
                    When(resource.matches('iexact', rank_keyword), then=0),
                    When(resource.matches('istartswith', rank_keyword), then=1),
                    default=2,
                )
                queryset = queryset.annotate(rank=rank_order).order_by('rank', 'name', 'id')
                columns = (*columns, 'rank')
            elif filters:
                queryset = queryset.order_by('name', 'id')
            if ids:
                rows = list(queryset.filter(pk__in=ids).values(*columns))
            else:
                rows = list(queryset.values(*columns)[:sample_size])

            if with_counts and rows:
                # Only count when an extra match proves the preview is incomplete.
                if not ids and len(rows) > limit:
                    counts[model_name] = queryset.values('pk').count()
                    rows = rows[:limit]
                else:
                    counts[model_name] = len(rows)

            resource.enrich(request.user, rows)
            for row in rows:
                rank = row['rank'] if rank_by_text else ids.get(row['id'], 0)
                item: SearchResult = {
                    'id': row['id'], 'name': row['name'], 'model': model_name,
                    'model_label': str(model._meta.verbose_name),
                    'content': resource.content(row),
                }
                if row.get('can_connect'):
                    item['can_connect'] = True
                if row.get('workbench_only'):
                    item['workbench_only'] = True
                results.append((rank, item))

        results.sort(key=lambda item: item[0])
        items = [item for _, item in results]
        data = {'results': items, 'counts': counts} if with_counts else items
        return Response(data, headers={'Cache-Control': 'private, no-store'})
