# ~*~ coding: utf-8 ~*~
from __future__ import unicode_literals
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers import WritableNestedModelSerializer
from common.serializers.fields import ReadableHiddenField
from common.serializers.mixin import CommonBulkModelSerializer
from ..models import Script
from ops.serializers import ScriptVariableSerializer
from ops.workspace_scope import WorkspaceResourceSerializerMixin
from .revision import RevisionFieldsMixin


class ScriptSerializer(RevisionFieldsMixin, WorkspaceResourceSerializerMixin, CommonBulkModelSerializer, WritableNestedModelSerializer):
    creator = ReadableHiddenField(default=serializers.CreateOnlyDefault(serializers.CurrentUserDefault()))
    variable = ScriptVariableSerializer(many=True, required=False, allow_null=True, label=_('Variable'))

    class Meta:
        model = Script
        read_only_field = [
            "id", "creator", "date_created", "date_updated", "created_by", "latest_revision",
            "has_unpublished_changes",
        ]
        fields_m2m = ['variable']
        fields = read_only_field + fields_m2m + [
            "id", "name", "module", "args", "comment", "workspace_id",
        ]
