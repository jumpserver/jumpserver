#!/usr/bin/env python
# -*- coding: utf-8 -*-
#

from rest_framework.viewsets import ViewSetMixin
from rest_framework_bulk.routes import BulkRouter

from . import api

app_name = 'labels'


class LabelRouter(BulkRouter):
    # Collection and detail writes differ even for the same HTTP method.
    binding_actions = {
        api.LabelContentTypeResourceViewSet: {'list', 'retrieve', 'bulk_update', 'destroy', 'selection'},
        api.LabeledResourceViewSet: {'list', 'retrieve', 'partial_update', 'destroy', 'bulk_destroy', 'counts'},
    }

    def get_method_map(self, viewset: type[ViewSetMixin], method_map: dict[str, str]) -> dict[str, str]:
        methods = super().get_method_map(viewset, method_map)
        allowed = self.binding_actions.get(viewset)
        if allowed is None:
            return methods
        return {
            method: action for method, action in methods.items()
            if action in allowed or action == 'render_to_json'
        }


router = LabelRouter()
router.register(r'labels', api.LabelViewSet, 'label')
router.register(r'labels/(?P<label>[^/.]+)/resource-types/(?P<res_type>[^/.]+)/resources',
                api.LabelContentTypeResourceViewSet, 'label-content-type-resource')
router.register(r'labeled-resources', api.LabeledResourceViewSet, 'labeled-resource')
router.register(r'resource-types', api.ContentTypeViewSet, 'content-type')

urlpatterns = router.urls
