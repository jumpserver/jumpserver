# -*- coding: utf-8 -*-
from typing import Any

from django.core.exceptions import ObjectDoesNotExist
from django.utils.translation import gettext, gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError

from common.serializers.fields import ReadableHiddenField, LabeledChoiceField
from common.serializers.mixin import CommonBulkModelSerializer
from common.utils import is_uuid
from common.utils.http import is_true
from ops.const import FieldType
from ops.parameters import (
    ParameterError, check_definition, check_var_name, coerce_value, parse_options, stored_default, typed_default,
)
from ops.models import Variable, Script, JobTemplate, Project
from ops.models.variable import VARIABLE_REFERENCE_HELP
from ops.serializers.mixin import FieldAliasMixin

__all__ = [
    'VariableSerializer', 'ScriptVariableSerializer', 'JobTemplateVariableSerializer', 'ProjectVariableSerializer',
    'VariableFormDataSerializer'
]


class VariableSerializer(FieldAliasMixin, CommonBulkModelSerializer):
    field_aliases = {'adhoc': 'script', 'playbook': 'project', 'job': 'job_template'}

    name = serializers.CharField(max_length=1024, label=_('Name'), required=True)
    var_name = serializers.CharField(
        max_length=1024, required=True, label=_('Variable name'),
        help_text=VARIABLE_REFERENCE_HELP,
    )
    creator = ReadableHiddenField(default=serializers.CurrentUserDefault())
    type = LabeledChoiceField(
        choices=FieldType.choices, default=FieldType.text, label=_("Variable Type")
    )
    default_value = serializers.JSONField(
        label=_('Default Value'), required=False, allow_null=True,
        help_text=_('Typed by the parameter: text, a number, true/false or a list for multiple select'),
    )
    extra_args = serializers.CharField(
        max_length=1024 * 16, label=_("ExtraVars"), required=False, allow_blank=True,
        help_text=_(
            "Each item is on a separate line, with each line separated by a colon. The part before the colon is the "
            "display content, and the part after the colon is the value.")
    )
    rules = serializers.DictField(
        label=_('Validation rules'), required=False,
        help_text=_('min_length, max_length, pattern, pattern_message (text); min, max, integer (number)'),
    )
    group = serializers.CharField(max_length=128, label=_('Group'), required=False, allow_blank=True)
    secret_default = serializers.CharField(
        max_length=4096, label=_('Secret default value'), required=False, allow_blank=True,
        write_only=True, trim_whitespace=False,
        help_text=_('Leave empty to keep the current value; send clear_secret_default to remove it'),
    )
    clear_secret_default = serializers.BooleanField(required=False, write_only=True, default=False)
    has_secret_default = serializers.BooleanField(read_only=True, label=_('Secret default set'))

    class Meta:
        model = Variable
        read_only_fields = ["id", "date_created", "date_updated", "created_by", "creator", "has_secret_default"]
        fields = read_only_fields + [
            "name", "var_name", "type", 'required', 'default_value', 'tips',
            'script', 'project', 'job_template', 'form_data', 'extra_args', 'rules', 'group',
            'secret_default', 'clear_secret_default',
        ]

    def validate_var_name(self, value):
        instance = self.instance if isinstance(self.instance, Variable) else None
        # Keep names saved before the rules existed working.
        if instance is not None and instance.var_name == value:
            return value
        try:
            return check_var_name(value)
        except ParameterError as e:
            raise serializers.ValidationError(str(e))

    def legacy_default(self, kind):
        data = self.initial_data if isinstance(self.initial_data, dict) else {}
        key = {FieldType.text: 'text_default_value', FieldType.select: 'select_default_value'}.get(kind)
        if key and key in data and 'default_value' not in data:
            return True, data.get(key)
        return False, None

    def validate(self, attrs: dict) -> dict:
        attrs = super().validate(attrs)
        instance = self.instance if isinstance(self.instance, Variable) else None
        kind = attrs.get('type') or (instance.type if instance else FieldType.text)
        existing = instance.extra_args if instance and instance.type == kind else {}
        rules = dict(attrs.pop('rules', existing) or {})
        if 'extra_args' in attrs:
            rules['options'] = attrs.pop('extra_args')
        elif instance is not None and 'options' not in rules:
            rules['options'] = (instance.extra_args or {}).get('options', '')
        try:
            attrs['extra_args'] = check_definition(kind, rules)
            if rules.get('usage') == 'environment':
                from ops.job_inputs import check_remote_name
                check_remote_name(attrs.get('var_name') or getattr(instance, 'var_name', ''))
            if rules.get('usage') == 'credential':
                attrs['default_value'] = None
        except ParameterError as e:
            raise serializers.ValidationError({'extra_args': str(e)})

        probe = Variable(type=kind, extra_args=attrs['extra_args'])
        found, legacy = self.legacy_default(kind)
        if 'default_value' in attrs or found:
            value = attrs.get('default_value') if 'default_value' in attrs else legacy
            if kind == FieldType.secret:
                value = None
            try:
                attrs['default_value'] = stored_default(probe, value)
            except ParameterError as e:
                raise serializers.ValidationError({'default_value': str(e)})

        clear = attrs.pop('clear_secret_default', False)
        secret = attrs.pop('secret_default', '')
        if kind != FieldType.secret or clear:
            attrs['secret_default'] = None
        elif secret:
            try:
                attrs['secret_default'] = coerce_value(probe, secret)
            except ParameterError as e:
                raise serializers.ValidationError({'secret_default': str(e)})
        return attrs

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data['default_value'] = typed_default(instance)
        # Older clients read the default per type.
        if instance.type == FieldType.select:
            data['select_default_value'] = instance.default_value
        if instance.type == FieldType.text:
            data['text_default_value'] = instance.default_value
        extra = instance.extra_args or {}
        data['extra_args'] = extra.get('options', '')
        data['rules'] = {k: v for k, v in extra.items() if k != 'options'}
        return data

    @classmethod
    def setup_eager_loading(cls, queryset):
        queryset = queryset.prefetch_related('script', 'job_template', 'project')
        return queryset


class ScriptVariableSerializer(VariableSerializer):
    script = serializers.PrimaryKeyRelatedField(queryset=Script.objects, required=False)

    class Meta(VariableSerializer.Meta):
        fields = VariableSerializer.Meta.fields


class JobTemplateVariableSerializer(VariableSerializer):
    job_template = serializers.PrimaryKeyRelatedField(queryset=JobTemplate.objects, required=False)

    class Meta(VariableSerializer.Meta):
        fields = VariableSerializer.Meta.fields


class ProjectVariableSerializer(VariableSerializer):
    project = serializers.PrimaryKeyRelatedField(queryset=Project.objects, required=False)

    class Meta(VariableSerializer.Meta):
        fields = VariableSerializer.Meta.fields


class VariableFormDataSerializer(serializers.Serializer):
    parameter_definitions: list

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.parameter_definitions = []

        request = self.context.get('request')
        if not request:
            return

        params = request.query_params
        if params.get('format') == 'openapi':
            return

        # `script` / `project` / `job_template` are the current names; the old
        # `adhoc` / `playbook` / `job` keep working (Luna command snippets use `adhoc`).
        job = params.get('job_template') or params.get('job')
        adhoc = params.get('script') or params.get('adhoc')
        playbook = params.get('project') or params.get('playbook')

        if not any([job, adhoc, playbook]):
            raise ValidationError(gettext("One of 'job', 'adhoc', or 'playbook' is required."))

        try:
            variables = Variable.objects.filter(
                job_template=job if job else None,
                script=adhoc if adhoc else None,
                project=playbook if playbook else None
            ).all()
        except ObjectDoesNotExist:
            raise ValidationError(gettext("Invalid job, adhoc, or playbook ID."))

        template = JobTemplate.objects.filter(id=job).select_related('latest_revision').first() \
            if job and is_uuid(job) else None
        if template is not None:
            # Runs use the published revision (`revision`, else the latest) unless the
            # draft is asked for, with the parameters of the script or project the
            # template references.
            from ops.revisions import (
                RevisionError, draft_project_revision, resolve_run_revisions, run_parameter_definitions,
            )
            revisions: dict = {}
            version = params.get('revision') or None
            if template.is_revisioned and is_true(params.get('draft')):
                revisions['project_revision'] = draft_project_revision(template)
            elif template.is_revisioned and template.latest_revision:
                try:
                    revisions = resolve_run_revisions(template, version=version)
                except RevisionError as e:
                    if version:
                        raise ValidationError(e.detail)
                    revisions = {'template_revision': template.latest_revision}
            try:
                variables = run_parameter_definitions(template, revisions)
            except ParameterError as exc:
                raise ValidationError({'parameters': str(exc)})

        elif playbook and is_uuid(playbook) and not adhoc and not job:
            project = Project.objects.select_related('latest_revision').filter(pk=playbook).first()
            if project and project.manifest and project.latest_revision:
                from ops.revisions import ParameterDefinition
                from ops.workspace_scope import has_resource_perm
                from workspaces.const import WorkspaceAction
                if not (request.user.has_perm('ops.view_project') and
                        has_resource_perm(project, request.user, WorkspaceAction.view)):
                    raise PermissionDenied()
                variables = [ParameterDefinition.from_dict(item) for item in project.latest_revision.content['parameters']]

        self.set_variables(variables)

    def set_variables(self, variables: Any) -> None:
        dynamic_fields = []
        for var in variables:
            if (var.extra_args or {}).get('usage') == 'credential':
                continue
            if getattr(var, 'input_source', 'auto') not in ('auto', 'runtime'):
                continue
            data = var.form_data
            if getattr(var, 'input_provided', False):
                data['required'] = False
                data['help_text'] = gettext('Leave empty to use the bound variable')
            dynamic_fields.append(data)
        # The run dialog lists these to build its form (with inherited parameters).
        self.parameter_definitions = dynamic_fields

        for field in dynamic_fields:
            self._add_field(field)

    def _add_field(self, field):
        field_type = field['type']
        required = field['required']
        var_name = field["var_name"]
        label = field["label"]
        help_text = field['help_text']
        default = field.get('default', None)
        rules = field.get('extra_args') or {}
        kwargs = {'label': label, 'help_text': help_text, 'required': required}

        if field_type == FieldType.select:
            self._add_select_field(field, var_name, required, label, help_text)
        elif field_type == FieldType.multi_select:
            choices = [(value, option_label) for option_label, value in parse_options(rules)]
            self.fields[var_name] = serializers.MultipleChoiceField(choices=choices, **kwargs)
        elif field_type == FieldType.number:
            limits = {k: rules[k] for k in ('min', 'max') if rules.get(k) is not None}
            limits = {'min_value' if k == 'min' else 'max_value': v for k, v in limits.items()}
            field_class = serializers.IntegerField if rules.get('integer', True) else serializers.FloatField
            self.fields[var_name] = field_class(allow_null=not required, **limits, **kwargs)
        elif field_type == FieldType.bool:
            self.fields[var_name] = serializers.BooleanField(**{**kwargs, 'required': False})
        elif field_type == FieldType.secret:
            # Write only: the run form shows a password input and no default.
            self.fields[var_name] = serializers.CharField(
                write_only=True, allow_blank=True, max_length=rules.get('max_length') or 4096,
                trim_whitespace=False, **{**kwargs, 'required': required and not field.get('has_default')},
            )
        elif field_type == FieldType.textarea:
            self.fields[var_name] = serializers.CharField(allow_blank=not required, trim_whitespace=False, **kwargs)
        else:
            self.fields[var_name] = serializers.CharField(
                max_length=rules.get('max_length') or 1024, allow_blank=not required, **kwargs
            )

        if default is not None and field_type != FieldType.secret:
            self.fields[var_name].default = default

    def _add_select_field(self, field, var_name, required, label, help_text):
        options_data = {value: option_label for option_label, value in parse_options(field.get('extra_args', {}))}
        if not options_data:
            raise ValidationError(gettext('Invalid options format: %(error)s') % {'error': var_name})
        self.fields[var_name] = LabeledChoiceField(
            choices=list(options_data.items()), required=required, label=label,
            help_text=help_text
        )
