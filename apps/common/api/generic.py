from rest_framework.viewsets import GenericViewSet, ModelViewSet
from rest_framework_bulk.generics import BulkModelViewSet

from common.drf.suggestions import SuggestionListMixin
from .mixin import CommonApiMixin, RelationMixin
from .permission import AllowBulkDestroyMixin


class JMSGenericViewSet(CommonApiMixin, GenericViewSet):
    pass


class JMSModelViewSet(CommonApiMixin, SuggestionListMixin, ModelViewSet):
    pass


class JMSBulkModelViewSet(CommonApiMixin, AllowBulkDestroyMixin, SuggestionListMixin, BulkModelViewSet):
    pass


class JMSBulkRelationModelViewSet(CommonApiMixin, RelationMixin, AllowBulkDestroyMixin, BulkModelViewSet):
    pass
