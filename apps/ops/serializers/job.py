import uuid
from datetime import datetime
from functools import cached_property
from typing import Any

from django.utils.translation import gettext_lazy as _
from django_celery_beat.models import PeriodicTask
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, ErrorDetail

from assets.models import Asset, Node
from common.serializers import WritableNestedModelSerializer
from common.serializers.fields import LabeledChoiceField, ReadableHiddenField, ObjectRelatedField
from ops.job_hooks import ACTIONS, JobEvent
from ops.job_schedule import apply_schedule, check_team_identity, job_source, schedule_hash
from ops.mixin import PeriodTaskSerializerMixin
from ops.const import FieldType, JobHostStatus, JobRetryScope, JobRunAs, JobStatus, JobTrigger, Types
from ops.credentials import (
    BindingError, check_template_bindings, hidden_in_playbooks, inventory_resources, merge_environment_ids,
    set_template_bindings,
)
from ops.models import (
    Credential, Inventory, JobTemplate, JobExecution, JobExecutionHost, Project, Script, Variable, VariableSet,
)
from ops.playbook_entry import PlaybookEntryError, SCRIPT_MODULES, check_entry_name, read_script, resolve_entry
from ops.run_options import RunOptionsField, clean_run_options, merge_run_options
from ops.run_preview import build_run_preview, check_run_preview
from ops.parameters import ParameterError, prefixed, resolve_run_parameters, secret_names_to_ask
from ops.revisions import (
    has_unpublished_changes, is_inline, job_edit_hash, pin_schedule_code, publish, update_active_settings,
)
from ops.serializers import JobTemplateVariableSerializer
from ops.serializers.mixin import FieldAliasMixin
from ops.serializers.revision import PublishSerializer, RevisionFieldsMixin, RevertDraftSerializer
from ops.serializers.inventory import (
    ACCOUNT_MODES, AccountOverridesField, TargetDefinitionField, check_target_group, environment_summary,
    uses_inventory_accounts,
)
from ops.targets import definition_refs, definition_var_names, is_empty_definition
from ops.workspace_scope import WorkspaceResourceSerializerMixin, can_stop_execution, workspace_scope_q
from workspaces.const import WorkspaceAction
from workspaces.models import Workspace
from workspaces.utils import has_workspace_perm
from users.models import User
from orgs.mixins.serializers import BulkOrgResourceModelSerializer


class InlineTargetsField(TargetDefinitionField):
    """The inline targets of a template: its assets and nodes (ungrouped hosts) with its
    target groups and vars."""

    def __init__(self, **kwargs):
        kwargs['source'] = '*'
        super().__init__(**kwargs)

    def to_internal_value(self, data):
        return {'targets': super().to_internal_value(data)}

    def to_representation(self, value):
        if not isinstance(value, JobTemplate) or value.pk is None:
            return super().to_representation({})
        return super().to_representation(inline_targets(value))


def inline_targets(job: JobTemplate) -> dict:
    return {
        'assets': [str(pk) for pk in job.assets.values_list('id', flat=True)],
        'nodes': [str(pk) for pk in job.nodes.values_list('id', flat=True)],
        **({'ranges': job.target_ranges} if job.target_ranges else {}),
        'groups': job.target_groups or [], 'vars': job.target_vars or {},
    }


class JobSchedulePreviewSerializer(PeriodTaskSerializerMixin):
    job = serializers.UUIDField(required=False)
    interval = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=65535)

    def get_fields(self) -> dict:
        fields = super().get_fields()
        fields['is_periodic'] = serializers.HiddenField(default=True)
        return {key: fields[key] for key in ('job', 'interval', 'crontab', 'is_periodic')}


class JobSchedulePreviewResultSerializer(serializers.Serializer):
    next_run = serializers.DateTimeField()
    timezone = serializers.CharField()


class JobHookSerializer(serializers.Serializer):
    event = serializers.ChoiceField(choices=JobEvent.choices)
    action = serializers.ChoiceField(choices=tuple(ACTIONS))
    recipients = serializers.ListField(
        child=serializers.ChoiceField(choices=('executor', 'owner')), allow_empty=False, max_length=2,
    )
    channels = serializers.ListField(
        child=serializers.ChoiceField(choices=('email', 'site_msg')), allow_empty=False, max_length=2,
    )

    def to_internal_value(self, data: Any) -> dict:
        # A PATCH replaces the entire list, so each rule still has to be complete.
        if isinstance(data, dict) and set(data) != set(self.fields):
            raise serializers.ValidationError(_('Invalid data'))
        return super().to_internal_value(data)


class RunPreviewSerializer(serializers.Serializer):
    draft = serializers.BooleanField(default=False)
    revision = serializers.IntegerField(min_value=1, required=False)
    run_options = RunOptionsField()


class JobScheduleActionSerializer(serializers.Serializer):
    schedule_hash = serializers.CharField(required=False, max_length=64)


class JobPublishSerializer(PublishSerializer):
    edit_hash = serializers.CharField(required=False, max_length=64)


class JobRevertDraftSerializer(RevertDraftSerializer):
    edit_hash = serializers.CharField(required=False, max_length=64)


class JobDraftConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = {'code': 'job_draft_conflict'}


class JobTemplateSerializer(
    RevisionFieldsMixin, FieldAliasMixin, WorkspaceResourceSerializerMixin, BulkOrgResourceModelSerializer, PeriodTaskSerializerMixin,
    WritableNestedModelSerializer,
):
    # Create only: other workspace members may edit the job without taking it over.
    creator = ReadableHiddenField(default=serializers.CreateOnlyDefault(serializers.CurrentUserDefault()))
    edit_hash = serializers.CharField(required=False, max_length=64)
    schedule_hash = serializers.SerializerMethodField()
    code_source = serializers.SerializerMethodField()
    schedule_fields = ('is_periodic', 'interval', 'crontab', 'run_as', 'owner')
    publish_after_save = serializers.BooleanField(write_only=True, required=False)
    run_after_save = serializers.BooleanField(label=_("Run on save"), default=False, required=False)
    nodes = serializers.ListField(required=False, child=serializers.CharField())
    date_last_run = serializers.DateTimeField(label=_('Date last run'), read_only=True)
    next_run = serializers.SerializerMethodField(label=_('Next execution time'))
    is_favorite = serializers.BooleanField(read_only=True)
    last_used = serializers.DateTimeField(read_only=True)
    status_choices = [
        *JobStatus.choices, ('queued', _('Queued')), ('cancelled', _('Cancelled')), ('partial', _('Partial success')),
    ]
    last_status = LabeledChoiceField(choices=status_choices, read_only=True)
    last_normal_status = LabeledChoiceField(choices=status_choices, read_only=True, allow_null=True)
    last_check_status = LabeledChoiceField(choices=status_choices, read_only=True, allow_null=True)
    name = serializers.CharField(label=_('Name'), max_length=128, allow_blank=True, required=False)
    assets = serializers.PrimaryKeyRelatedField(label=_('Assets'), queryset=Asset.objects, many=True, required=False)
    nodes = ObjectRelatedField(label=_('Nodes'), queryset=Node.objects, many=True, required=False)
    variable = JobTemplateVariableSerializer(many=True, required=False, allow_null=True, label=_('Variable'))
    parameters = serializers.DictField(label=_('Parameters'), default=dict, write_only=True, required=False,
                                       allow_null=True)
    run_as = LabeledChoiceField(
        choices=JobRunAs.choices, default=JobRunAs.owner, required=False, label=_('Scheduled run as'),
    )
    owner = ObjectRelatedField(
        queryset=User.objects, required=False, allow_null=True, default=None, attrs=('id', 'name', 'username'),
        label=_('Owner'), help_text=_('Scheduled runs use this identity when they run as the owner'),
    )
    hooks = serializers.ListField(child=JobHookSerializer(), required=False, max_length=32)
    run_options = RunOptionsField(help_text=_('Default Ansible options of runs: forks, dry run, diff, tags, host limit'))
    variable_sets = ObjectRelatedField(
        queryset=VariableSet.objects, many=True, required=False, label=_('Variable sets'),
        help_text=_('Variable sets of the workspace, in order; later ones win'),
    )
    credentials = ObjectRelatedField(
        queryset=Credential.objects, many=True, required=False, attrs=('id', 'name', 'kind'), label=_('Credentials'),
    )
    binding_variables = serializers.SerializerMethodField(
        label=_('Variables of variable sets'),
        help_text=_('The variables the bound variable sets provide, and which set wins (detail only)'),
    )
    inventory = ObjectRelatedField(
        queryset=Inventory.objects, required=False, allow_null=True, attrs=('id', 'name'), label=_('Inventory'),
        help_text=_('Jobs using a workspace inventory have no inline targets'),
    )
    input_bindings = serializers.DictField(
        child=serializers.DictField(), required=False, label=_('Parameter sources'),
    )
    inventory_credentials = serializers.ListField(
        child=serializers.UUIDField(), required=False, label=_('Inventory credentials'),
    )
    environment = serializers.SerializerMethodField()
    account_mode = serializers.ChoiceField(choices=ACCOUNT_MODES, required=False)
    account_overrides = AccountOverridesField(required=False)
    targets = InlineTargetsField(
        required=False, label=_('Inline targets'),
        help_text=_('Inline targets: {ranges, assets, nodes, groups, vars} (see inventories); assets and nodes are the '
                    'same as the assets and nodes fields'),
    )
    target_group = serializers.CharField(
        required=False, allow_blank=True, max_length=64, label=_('Target group'),
        help_text=_('Restrict execution to this target group. Leave empty for all hosts.'),
    )
    target_refs = serializers.SerializerMethodField(
        label=_('Target references'),
        help_text=_('Names of the assets, nodes, tags and platforms the inline targets reference (detail only)'),
    )
    field_aliases = {'playbook': 'project'}

    def to_internal_value(self, data: dict) -> dict:
        instant = data.get('instant', False)
        job_type = data.get('type', '')
        _uid = str(uuid.uuid4()).split('-')[-1]
        if instant:
            data['name'] = f'job-{_uid}'
        if job_type == 'upload_file':
            data['name'] = f'upload_file-{_uid}'
        # Check the submitted keys before serializer defaults add job-level account settings.
        inventory_only = self.instance is None and uses_inventory_accounts(data)
        attrs = super().to_internal_value(data)
        attrs.pop('edit_hash', None)  # Checked under the view's row lock, never stored.
        # The editor omits hooks on PUT. Only an explicit empty list should clear them.
        if 'hooks' not in data:
            attrs.pop('hooks', None)
        if self.instance is not None:
            for field in self.schedule_fields:
                if field not in data:
                    attrs.pop(field, None)
        if inventory_only:
            attrs['account_mode'] = 'inventory'
        return attrs

    def get_request_user(self):
        request = self.context.get('request')
        user = request.user if request else None
        return user

    def get_periodic_variable(self, variables):
        # Scheduled runs take the parameter defaults when they start; secrets are never copied here.
        periodic_variable = {}
        for variable in variables:
            if variable.get('type') == FieldType.secret:
                continue
            periodic_variable[variable['var_name']] = variable.get('default_value')
        return periodic_variable

    workspace_unique_fields = ('name', 'type')

    def is_quick_run(self, attrs: dict) -> bool:
        return bool(attrs.get('instant')) or attrs.get('type') == Types.upload_file

    def validate_workspace_playbook(self, attrs: dict) -> None:
        playbook = attrs.get('project')
        if playbook is None or 'request' not in self.context:
            return
        instance = self.instance if isinstance(self.instance, JobTemplate) else None
        workspace = attrs.get('workspace') or (instance.workspace if instance and instance.workspace_id else None)
        if not isinstance(workspace, Workspace):
            return
        visible = workspace_scope_q(workspace, self.get_workspace_user())
        if not Project.objects.filter(visible, id=playbook.id).exists():
            raise serializers.ValidationError({'project': _('The playbook is not in this workspace')})
        if playbook.is_git and playbook.latest_revision_id is None:
            raise serializers.ValidationError({'project': _('The Git project has not been synced yet')})

    def validate_workspace_script(self, attrs: dict) -> None:
        script = attrs.get('script')
        if script is None or 'request' not in self.context:
            return
        instance = self.instance if isinstance(self.instance, JobTemplate) else None
        workspace = attrs.get('workspace') or (instance.workspace if instance and instance.workspace_id else None)
        if not isinstance(workspace, Workspace):
            return
        visible = workspace_scope_q(workspace, self.get_workspace_user())
        if not Script.objects.filter(visible, id=script.id).exists():
            raise serializers.ValidationError({'script': _('The script is not in this workspace')})

    def validate_pinned_revisions(self, attrs: dict) -> None:
        from ops.revisions import get_revision
        instance = self.instance if isinstance(self.instance, JobTemplate) else None
        for name in ('script', 'project', 'inventory'):
            pinned_name = f'{name}_revision'
            if name not in attrs and pinned_name not in attrs:
                continue
            resource = attrs[name] if name in attrs else getattr(instance, name, None)
            pinned = attrs[pinned_name] if pinned_name in attrs else getattr(instance, pinned_name, None)
            if pinned and (resource is None or get_revision(resource, pinned) is None):
                raise serializers.ValidationError({pinned_name: _('This revision does not exist')})

    def validate_run_identity(self, attrs: dict) -> None:
        """Who scheduled runs run as.

        Personal jobs always run as their owner, the workspace user. In team
        workspaces only workspace owners may choose System or hand the job to
        someone else, and the owner must be allowed to run jobs.
        """
        if 'request' not in self.context:
            return
        user = self.get_workspace_user()
        instance = self.instance if isinstance(self.instance, JobTemplate) else None
        workspace = attrs.get('workspace') or (instance.workspace if instance and instance.workspace_id else None)
        team = workspace if isinstance(workspace, Workspace) and workspace.is_team else None
        run_as = attrs.get('run_as', instance.run_as if instance else JobRunAs.owner)
        if team is None:
            if run_as == JobRunAs.system:
                raise serializers.ValidationError({'run_as': _('Only jobs of team workspaces can run as System')})
            attrs['owner'] = instance.effective_owner if instance else user
            return

        current_owner = instance.effective_owner if instance else None
        owner = attrs.get('owner') or current_owner or user
        check_team_identity(team, user, instance, run_as, owner)
        if instance is None or 'owner' in attrs:
            attrs['owner'] = owner

    def get_schedule_hash(self, obj: JobTemplate) -> str:
        return schedule_hash(obj)

    def get_code_source(self, obj: JobTemplate) -> dict | None:
        snapshot = obj.latest_revision
        if not snapshot:
            return None
        for kind in ('script', 'project'):
            source = job_source(obj, kind)
            if source:
                return {'name': source.name, 'version': snapshot.content.get(kind + '_revision')}
        if is_inline(snapshot.content):
            return {'name': '', 'version': snapshot.code_version}
        return None

    def pin_code(self, attrs: dict, job: JobTemplate | None) -> None:
        """A scheduled job executes the selected release, never a moving branch."""
        if not attrs.get('is_periodic', bool(job and (job.is_periodic or job.schedule_paused_reason))):
            return
        for key in ('script', 'project'):
            resource = attrs.get(key, getattr(job, key, None))
            pin = key + '_revision'
            if resource and not attrs.get(pin, getattr(job, pin, None)) and resource.latest_revision:
                attrs[pin] = resource.latest_revision.version

    def validate_entry(self, attrs: dict) -> None:
        """Validate the selected file against the same revision used for execution."""
        from ops.revisions import get_revision, project_view

        if not any(field in attrs for field in ('playbook_entry', 'project', 'project_revision', 'type', 'script', 'module')):
            return
        instance = self.instance if isinstance(self.instance, JobTemplate) else None
        job_type = attrs.get('type') or (instance.type if instance else Types.adhoc)
        project = attrs.get('project', instance.project if instance else None)
        if project is None:
            attrs['playbook_entry'] = ''
            return
        script = attrs.get('script', instance.script if instance else None)
        expected = Types.adhoc if project.kind == 'script' else Types.playbook
        if job_type != expected or script is not None:
            raise serializers.ValidationError({'project': _('The project does not match the job type')})
        entry = attrs.get('playbook_entry', instance.playbook_entry if instance else '')
        version = attrs.get('project_revision', instance.project_revision if instance else None)
        view = project_view(project, get_revision(project, version))
        try:
            if project.kind == 'script':
                read_script(view.work_dir, view.resolve_entry(entry))
                if not instance or instance.project_id != project.pk:
                    attrs.setdefault('module', None)
                if attrs.get('module') and attrs['module'] not in SCRIPT_MODULES.values():
                    raise serializers.ValidationError({'module': _('Invalid script module')})
                attrs['args'] = ''
            elif entry:
                entry = resolve_entry(view.work_dir, check_entry_name(entry))
        except PlaybookEntryError as e:
            raise serializers.ValidationError({'playbook_entry': str(e)})
        attrs['playbook_entry'] = entry

    def merged_targets(self, attrs: dict, instance: JobTemplate | None) -> dict:
        """The inline targets after this write."""
        if 'targets' in attrs:
            return attrs['targets']
        current = inline_targets(instance) if instance is not None and instance.pk else {
            'assets': [], 'nodes': [], 'groups': [], 'vars': {},
        }
        if 'assets' in attrs:
            current['assets'] = [str(a.pk) for a in attrs['assets']]
        if 'nodes' in attrs:
            current['nodes'] = [str(n.pk) for n in attrs['nodes']]
        return current

    def validate_targets_source(self, attrs: dict) -> None:
        """An inventory of the workspace, or inline targets; quick runs freeze assets and accounts."""
        watched = ('targets', 'inventory', 'assets', 'nodes', 'inventory_revision', 'instant', 'type',
                   'account_mode', 'account_overrides', 'target_group')
        if not any(name in attrs for name in watched):
            return
        instance = self.instance if isinstance(self.instance, JobTemplate) else None
        inventory = attrs['inventory'] if 'inventory' in attrs else (instance.inventory if instance else None)
        targets = self.merged_targets(attrs, instance)
        quick = attrs.get('instant', instance.instant if instance else False) or \
            (attrs.get('type') or (instance.type if instance else None)) == Types.upload_file
        mode = attrs.get('account_mode', instance.account_mode if instance else 'inherit')
        overrides = attrs.get('account_overrides', instance.account_overrides if instance else [])
        if mode == 'inventory':
            if inventory is None:
                raise serializers.ValidationError({'inventory': _('This field is required.')})
            if attrs.get('account_overrides'):
                raise serializers.ValidationError({'inventory': _('Invalid targets')})
        if mode == 'custom' and not overrides:
            raise serializers.ValidationError({'account_overrides': _('This field is required.')})
        if mode != 'custom':
            attrs['account_overrides'] = []
        if quick and (inventory is not None or targets.get('groups') or targets.get('vars')
                      or targets.get('ranges') or mode not in ('inherit', 'custom')):
            raise serializers.ValidationError({'targets': _(
                'Quick commands and file transfers run on assets and nodes, without inventories, groups or vars')})
        if quick and mode == 'custom':
            # A quick run may only carry one exact account per confirmed asset. No
            # dynamic selectors, missing assignments or fallback to another account.
            ids = [pk for rule in overrides for pk in rule['ids']]
            if (targets.get('nodes') or any(rule['kind'] != 'assets' for rule in overrides)
                    or len(ids) != len(set(ids)) or set(ids) != set(targets['assets'])):
                raise serializers.ValidationError({'account_overrides': _('Invalid targets')})
            usernames = {rule['account'] for rule in overrides}
            attrs['runas'] = next(iter(usernames)) if len(usernames) == 1 else ''
            attrs['runas_policy'] = 'skip'
        if inventory is None:
            if attrs.get('inventory_revision'):
                raise serializers.ValidationError({'inventory_revision': _('Choose an inventory first')})
            return
        if not is_empty_definition(targets):
            raise serializers.ValidationError({'inventory': _(
                'Use an inventory or inline targets, not both; clear the assets, nodes, groups and vars first')})
        workspace = attrs.get('workspace') or (instance.workspace if instance and instance.workspace_id else None)
        if 'request' in self.context and isinstance(workspace, Workspace):
            visible = workspace_scope_q(workspace, self.get_workspace_user())
            if not Inventory.objects.filter(visible, id=inventory.id).exists():
                raise serializers.ValidationError({'inventory': _('The inventory is not in this workspace')})
        elif str(getattr(inventory, 'workspace_id', None)) != str(getattr(workspace, 'id', None)):
            raise serializers.ValidationError({'inventory': _('The inventory is not in this workspace')})

    def validate_inventory_credentials(self, value: list[uuid.UUID]) -> list[str]:
        return sorted(str(pk) for pk in value)

    def inventory_content(self, attrs: dict, instance: JobTemplate | None) -> dict:
        from ops.revisions import get_revision
        inventory = attrs.get('inventory', instance.inventory if instance else None)
        if not inventory:
            return {}
        version = attrs.get('inventory_revision', instance.inventory_revision if instance else None)
        revision = get_revision(inventory, version)
        return revision.content if revision is not None else {}

    def validate_target_group_of(self, attrs: dict) -> None:
        """Check the group against the same pinned or published inventory used by the runner."""
        watched = ('target_group', 'targets', 'inventory', 'inventory_revision', 'type', 'instant')
        if not any(name in attrs for name in watched):
            return
        instance = self.instance if isinstance(self.instance, JobTemplate) else None
        group = attrs['target_group'] if 'target_group' in attrs else (instance.target_group if instance else '')
        group = (group or '').strip()
        job_type = attrs.get('type') or (instance.type if instance else Types.adhoc)
        instant = attrs.get('instant', instance.instant if instance else False)
        inventory = attrs['inventory'] if 'inventory' in attrs else (instance.inventory if instance else None)
        supported = not instant and (
            job_type == Types.adhoc or (job_type == Types.playbook and inventory is not None)
        )
        if not group or not supported:
            if group and 'target_group' in attrs:
                raise serializers.ValidationError({'target_group': _('Invalid targets')})
            attrs['target_group'] = ''
            return
        definition = self.inventory_content(attrs, instance) if inventory else self.merged_targets(attrs, instance)
        check_target_group(definition, group)
        attrs['target_group'] = group

    def target_var_names(self, attrs: dict, instance: JobTemplate | None) -> set[str]:
        inventory = attrs['inventory'] if 'inventory' in attrs else (instance.inventory if instance else None)
        if inventory is not None:
            return definition_var_names(self.inventory_content(attrs, instance))
        return definition_var_names(self.merged_targets(attrs, instance))

    def bound(self, instance: JobTemplate | None) -> tuple[list[VariableSet], list[Credential]]:
        if instance is None or instance.pk is None:
            return [], []
        links = sorted(instance.variable_set_links.all(), key=lambda link: link.order)
        return [link.variable_set for link in links], [link.credential for link in instance.credential_links.all()]

    def input_definitions(self, attrs: dict, instance: JobTemplate | None, job_type: str) -> list:
        from ops.revisions import ParameterDefinition, get_revision, merge_parameter_definitions, variables_of
        own: list = variables_of(instance) if instance is not None else []
        if 'variable' in attrs:
            saved = {item.var_name: item.secret_default for item in own}
            own = [ParameterDefinition.from_dict(item, item.get('secret_default', saved.get(item.get('var_name'))))
                   for item in attrs.get('variable') or []]
        project = attrs.get('project', getattr(instance, 'project', None))
        key = 'project' if job_type == Types.playbook or project else 'script'
        resource = attrs.get(key, getattr(instance, key, None))
        if not resource:
            return own
        pin = key + '_revision'
        revision = get_revision(resource, attrs.get(pin, getattr(instance, pin, None)))
        inherited: list = variables_of(resource)
        if revision:
            secrets = {} if revision.content.get('manifest') else {item.var_name: item.secret_default for item in inherited}
            inherited = [ParameterDefinition.from_dict(item, secrets.get(item.get('var_name')))
                         for item in revision.content.get('parameters', [])]
        # Own defaults and labels may vary, but the chosen release owns its input contract.
        by_name = {item.var_name: item for item in inherited}
        for item in own:
            source = by_name.get(item.var_name)
            if source and (source.type != item.type or source.required != item.required
                           or (source.extra_args or {}) != (item.extra_args or {})):
                raise serializers.ValidationError({'variable': {item.var_name: _('Invalid input mapping')}})
        return merge_parameter_definitions(inherited, own)

    def validate_bindings(self, attrs: dict) -> None:
        """Bound credentials and variable sets: same workspace, no clashing extra vars."""
        watched = ('variable_sets', 'credentials', 'variable', 'script', 'project', 'type', 'targets',
                   'inventory', 'inventory_revision', 'inventory_credentials', 'input_bindings',
                   'script_revision', 'project_revision', 'is_periodic')
        if not any(name in attrs for name in watched):
            return
        instance = self.instance if isinstance(self.instance, JobTemplate) else None
        variable_sets, credentials = self.bound(instance)
        variable_sets = list(attrs['variable_sets']) if 'variable_sets' in attrs else variable_sets
        credentials = list(attrs['credentials']) if 'credentials' in attrs else credentials
        inventory = attrs.get('inventory', instance.inventory if instance else None)
        if 'inventory' in attrs and (not inventory or not instance or instance.inventory_id != inventory.id):
            attrs.setdefault('inventory_credentials', [])
        selected = attrs.get('inventory_credentials', instance.inventory_credentials if instance else [])
        workspace = attrs.get('workspace') or (instance.workspace if instance and instance.workspace_id else None)
        job_type = attrs.get('type') or (instance.type if instance else Types.adhoc)
        try:
            source = self.inventory_content(attrs, instance)
            group_ids, credential_ids = merge_environment_ids(
                (source.get('variable_sets', []), source.get('credentials', [])), selected,
                [str(v.pk) for v in variable_sets], [str(c.pk) for c in credentials],
            )
            if inventory and (source.get('variable_sets') or selected):
                variable_sets, credentials = inventory_resources(
                    inventory, {'variable_sets': group_ids, 'credentials': credential_ids},
                )
            from ops.job_inputs import input_values, validate_mapping
            definitions = self.input_definitions(attrs, instance, job_type)
            names = [v.var_name for v in definitions if (v.extra_args or {}).get('usage') != 'credential']
            check_template_bindings(
                workspace.id if isinstance(workspace, Workspace) else None, job_type,
                variable_sets, credentials, names,
                target_var_names=self.target_var_names(attrs, instance),
            )
            mapping = attrs.get('input_bindings', instance.input_bindings if instance else {})
            targets = source if inventory else self.merged_targets(attrs, instance)
            available = input_values(variable_sets, targets.get('vars') or {})
            current = instance.published_schedule if instance else {}
            periodic = attrs.get('is_periodic', current.get('is_periodic', False))
            if instance and instance.schedule_paused_reason:
                # A paused schedule validates its published inputs on resume.
                periodic = False
            validate_mapping(mapping, definitions, credentials, available, periodic)
        except BindingError as e:
            detail = e.args[0] if e.args else str(e)
            raise serializers.ValidationError(detail if isinstance(detail, dict) else {'credentials': detail})
        except ParameterError as e:
            raise serializers.ValidationError({'input_bindings': str(e)})

    @staticmethod
    def apply_targets(validated_data: dict) -> None:
        """Store inline targets: assets and nodes in their fields, groups and vars as JSON."""
        targets = validated_data.pop('targets', None)
        if targets is None:
            return
        validated_data['assets'] = list(Asset.objects.filter(id__in=targets['assets']))
        validated_data['nodes'] = list(Node.objects.filter(id__in=targets['nodes']))
        validated_data['target_ranges'] = targets.get('ranges', [])
        validated_data['target_groups'] = targets['groups']
        validated_data['target_vars'] = targets['vars']

    def create(self, validated_data):
        variable_sets = validated_data.pop('variable_sets', None)
        credentials = validated_data.pop('credentials', None)
        self.apply_targets(validated_data)
        if not validated_data.get('inventory'):
            validated_data['inventory_revision'] = None
        instance = super().create(validated_data)
        set_template_bindings(instance, variable_sets, credentials)
        return instance

    def update(self, instance: JobTemplate, validated_data: dict) -> JobTemplate:
        plan = {key: validated_data.pop(key) for key in self.schedule_fields if key in validated_data}
        user = self.get_workspace_user()
        if validated_data and set(validated_data) <= {'name', 'comment'} and instance.latest_revision_id:
            instance = super().update(instance, validated_data)
            update_active_settings(instance, user, {'name': instance.name, 'comment': instance.comment})
        elif validated_data:
            variable_sets = validated_data.pop('variable_sets', None)
            credentials = validated_data.pop('credentials', None)
            self.apply_targets(validated_data)
            if 'inventory' in validated_data and validated_data['inventory'] is None:
                validated_data['inventory_revision'] = None
            instance = super().update(instance, validated_data)
            set_template_bindings(instance, variable_sets, credentials)
            if instance.is_revisioned:
                publish(instance, user)
        if plan:
            if plan.get('is_periodic', instance.is_periodic):
                pin_schedule_code(instance, user)
            apply_schedule(instance, plan, user)
        return instance

    def to_representation(self, instance: Any) -> dict:
        data = super().to_representation(instance)
        if isinstance(instance, JobTemplate) and instance.pk is not None:
            if self.parent is None and instance.is_revisioned:
                data['edit_hash'] = job_edit_hash(instance)
            variable_sets, credentials = self.bound(instance)
            data['variable_sets'] = [{'id': str(v.id), 'name': v.name} for v in variable_sets]
            data['credentials'] = [
                {'id': str(c.id), 'name': c.name, 'kind': c.kind} for c in sorted(credentials, key=lambda c: c.name)
            ]
        return data

    @cached_property
    def scheduled_tasks(self) -> dict[str, PeriodicTask]:
        # The list serializer shares one child across the page. Load Beat cursors in one query.
        jobs = getattr(self.parent, 'instance', None)
        if jobs is None:
            return {}
        names = [job.get_register_task()[0] for job in jobs if job.is_periodic]
        return PeriodicTask.objects.filter(enabled=True).select_related('crontab', 'interval').in_bulk(
            names, field_name='name',
        )

    def get_next_run(self, obj: JobTemplate) -> datetime | None:
        request = self.context.get('request')
        if not isinstance(obj, JobTemplate) or not obj.is_periodic:
            return None
        if not request or request.query_params.get('scheduled') != 'true':
            return None
        task = self.scheduled_tasks.get(obj.get_register_task()[0])
        if not task or not (task.interval or task.crontab):
            return None
        # Like the preview, use the interval cursor or the next cron occurrence in the schedule's timezone.
        now = task.schedule.now()
        if task.start_time and task.start_time > now:
            return task.start_time
        after = task.last_run_at if task.interval and task.last_run_at else now
        try:
            due = obj.get_next_run_time(after=after)
        except (ValueError, RuntimeError, OverflowError):
            return None
        return max(now, due) if due else None

    def get_target_refs(self, obj) -> dict | None:
        view = self.context.get('view')
        if getattr(view, 'action', None) != 'retrieve' or not isinstance(obj, JobTemplate):
            return None
        definition = inline_targets(obj)
        definition['ranges'] = definition.get('ranges', []) + obj.account_overrides
        return definition_refs(definition)

    def get_environment(self, obj: Any) -> dict | None:
        if not isinstance(obj, JobTemplate) or not obj.inventory_id or getattr(
                self.context.get('view'), 'action', None) != 'retrieve':
            return None
        source = self.inventory_content({}, obj)
        try:
            groups, credentials = inventory_resources(obj.inventory, {
                'variable_sets': source.get('variable_sets', []),
                'credentials': [pk for pk in obj.inventory_credentials if pk in source.get('credentials', [])],
            })
        except BindingError:
            return None
        return environment_summary(groups, credentials)

    def get_binding_variables(self, obj: Any) -> list[dict] | None:
        view = self.context.get('view')
        if getattr(view, 'action', None) != 'retrieve' or not isinstance(obj, JobTemplate):
            return None
        provided: dict[str, dict] = {}
        groups = self.bound(obj)[0]
        if obj.inventory_id:
            source = self.inventory_content({}, obj)
            try:
                defaults, _credentials = inventory_resources(
                    obj.inventory, {'variable_sets': source.get('variable_sets') or []},
                )
            except BindingError:
                defaults = []
            groups = defaults + groups
        for variable_set in groups:
            for item in variable_set.variables or []:
                if item.get('name'):
                    provided[prefixed(item['name'])] = {
                        'name': prefixed(item['name']), 'secret': bool(item.get('secret')),
                        'hidden_in_playbooks': hidden_in_playbooks(prefixed(item['name'])),
                        'value': '' if item.get('secret') else item.get('value', ''),
                        'variable_set': {'id': str(variable_set.id), 'name': variable_set.name},
                    }
        return list(provided.values())

    def validate(self, attrs: dict) -> dict:
        # Only a confirmed edit may activate the contents of a pre-migration draft.
        confirmed = attrs.pop('publish_after_save', False)
        instance = self.instance
        if isinstance(instance, JobTemplate) and self.partial and {'interval', 'crontab'}.intersection(attrs):
            current = instance.published_schedule
            attrs.setdefault('is_periodic', current['is_periodic'])
            if attrs['is_periodic'] and not (attrs.get('interval') or attrs.get('crontab')):
                attrs.setdefault('interval', current['interval'])
                attrs.setdefault('crontab', current['crontab'])
                if not (attrs['interval'] or attrs['crontab']):
                    raise serializers.ValidationError({'is_periodic': _('Require interval or crontab setting')})
        attrs = super().validate(attrs)
        if isinstance(instance, JobTemplate):
            if not self.partial and not {'is_periodic', 'interval', 'crontab'}.intersection(self.initial_data):
                # The periodic mixin normally supplies defaults on PUT.
                for key in ('is_periodic', 'interval', 'crontab'):
                    attrs.pop(key, None)
            if self.partial and set(attrs).issubset((*self.schedule_fields, 'name', 'comment')):
                if any(key in attrs for key in self.schedule_fields):
                    self.validate_run_identity(attrs)
                return attrs
        if attrs.get('hooks', getattr(self.instance, 'hooks', [])) and (
                attrs.get('instant', getattr(self.instance, 'instant', False)) or
                attrs.get('type', getattr(self.instance, 'type', None)) == Types.upload_file):
            raise serializers.ValidationError({'hooks': _('Invalid job type')})
        if isinstance(instance, JobTemplate) and instance.is_revisioned and self.is_quick_run(attrs):
            raise serializers.ValidationError({'type': _('Invalid job type')})
        self.validate_targets_source(attrs)
        self.validate_target_group_of(attrs)
        self.validate_workspace_playbook(attrs)
        self.validate_workspace_script(attrs)
        self.pin_code(attrs, instance if isinstance(instance, JobTemplate) else None)
        self.validate_pinned_revisions(attrs)
        self.validate_bindings(attrs)
        self.validate_entry(attrs)
        if instance is None or any(field in attrs for field in self.schedule_fields):
            self.validate_run_identity(attrs)
        if 'run_options' in attrs:
            instance = self.instance if isinstance(self.instance, JobTemplate) else None
            job_type = attrs.get('type') or (instance.type if instance else Types.adhoc)
            options = clean_run_options(attrs['run_options'], job_type)
            if options.get('target_group'):
                raise serializers.ValidationError({'run_options': _('Invalid targets')})
            attrs['run_options'] = options
        options = attrs.get('run_options', getattr(self.instance, 'run_options', None)) or {}
        if options.get('prompt_target_group') and attrs.get('target_group', getattr(self.instance, 'target_group', '')):
            raise serializers.ValidationError({'target_group': _('Invalid targets')})
        if isinstance(instance, JobTemplate) and instance.latest_revision_id and not confirmed:
            if has_unpublished_changes(instance):
                raise JobDraftConflict()
        if attrs.get('is_periodic') is True:
            attrs['periodic_variable'] = self.get_periodic_variable(attrs.get('variable', []))
        return attrs

    class Meta:
        model = JobTemplate
        read_only_fields = [
            "id", "is_favorite", "last_used", "last_status", "last_normal_status", "last_check_status",
            "date_last_run", "date_created", "periodic_display", "next_run", "schedule_timezone",
            "date_updated", "average_time_cost", "created_by", "material", "schedule_paused_reason",
            "latest_revision", "has_unpublished_changes", "draft_schedule", "schedule_hash", "code_source",
        ]
        fields_m2m = ['variable']
        fields = read_only_fields + [
            "name", "instant", "type", "module", "edit_hash",
            "args", "project", "assets",
            "runas_policy", "runas", "account_mode", "account_overrides", "creator",
            "timeout", "chdir", "comment", "summary",
            "is_periodic", "interval", "crontab", "nodes",
            "run_after_save", "publish_after_save", "parameters", "periodic_variable",
            "workspace_id", "run_as", "owner", "run_options", "playbook_entry", "hooks",
            "script", "script_revision", "project_revision",
            "input_bindings", "variable_sets", "credentials", "binding_variables",
            "inventory", "inventory_revision", "inventory_credentials", "environment", "targets", "target_refs", "target_group",
        ] + fields_m2m
        extra_kwargs = {
            'average_time_cost': {'label': _('Duration')},
        }


class FileSerializer(serializers.Serializer):
    files = serializers.FileField(allow_empty_file=True, max_length=128)

    class Meta:
        ref_name = "JobFileSerializer"


class JobExecutionResultSerializer(serializers.ModelSerializer):
    class Meta:
        model = JobExecution
        fields = read_only_fields = ['id', 'result']


class JobTaskStopSerializer(serializers.Serializer):
    task_id = serializers.UUIDField()
    queued_only = serializers.BooleanField(default=False)

    class Meta:
        ref_name = "JobTaskStopSerializer"


class FileUploadCancelSerializer(serializers.Serializer):
    job_id = serializers.UUIDField()


class ExecutionControlSerializer(serializers.Serializer):
    can_stop = serializers.SerializerMethodField()
    queue_time = serializers.FloatField(read_only=True, label=_('Queue time'))

    def get_can_stop(self, obj: JobExecution) -> bool:
        request = self.context.get('request')
        if not request or obj.is_finished or not obj.task_id:
            return False
        if obj.creator_id == request.user.pk:
            return True
        # For other people's runs the permission is the same throughout a workspace.
        allowed = self.context.setdefault('stop_permissions', {})
        if obj.workspace_id not in allowed:
            allowed[obj.workspace_id] = can_stop_execution(obj, request.user)
        return allowed[obj.workspace_id]


class QueueItemSerializer(ExecutionControlSerializer):
    id = serializers.UUIDField()
    task_id = serializers.UUIDField(allow_null=True)
    workspace_id = serializers.UUIDField(allow_null=True)
    name = serializers.CharField(source='job_template.name', default='')
    time_cost = serializers.FloatField()


class QueueGroupSerializer(serializers.Serializer):
    count = serializers.IntegerField()
    items = QueueItemSerializer(many=True)


class ExecutionQueueSerializer(serializers.Serializer):
    queued = QueueGroupSerializer()
    running = QueueGroupSerializer()


class JobExecutionSerializer(FieldAliasMixin, BulkOrgResourceModelSerializer, ExecutionControlSerializer):
    field_aliases = {'job': 'job_template'}
    parameters = serializers.DictField(label=_('Parameters'), required=False, default=dict)
    creator = ReadableHiddenField(default=serializers.CurrentUserDefault())
    job_type = serializers.ReadOnlyField(source='get_job_type_display', label=_("Job type"))
    material = serializers.ReadOnlyField(label=_("Command"))
    status = LabeledChoiceField(choices=JobStatus.choices, label=_('Status'), read_only=True)
    is_success = serializers.ReadOnlyField(label=_("Is success"))
    is_finished = serializers.ReadOnlyField(label=_("Is finished"))
    time_cost = serializers.ReadOnlyField(label=_("Duration"))
    trigger = LabeledChoiceField(choices=JobTrigger.choices, read_only=True, label=_('Trigger'))
    run_options = RunOptionsField(help_text=_('Options of this run; the keys given replace the job defaults'))
    retry_of = ObjectRelatedField(
        read_only=True, attrs=('id', 'date_created', 'status'), label=_('Retry of'),
    )
    retry_scope = LabeledChoiceField(
        choices=JobRetryScope.choices, read_only=True, allow_blank=True, label=_('Retry scope'),
    )
    host_counts = serializers.SerializerMethodField(
        label=_('Host counts'), help_text=_('Hosts per result status (detail only)'),
    )
    rerun = serializers.SerializerMethodField(
        label=_('Rerun'), help_text=_('Which reruns the current user may start (detail only)'),
    )
    preview_hash = serializers.CharField(write_only=True, required=False, max_length=64)
    draft = serializers.BooleanField(
        write_only=True, required=False, default=False, label=_('Run the draft'),
        help_text=_('Run the unpublished draft instead of a published revision (needs the edit role)'),
    )
    revision = serializers.IntegerField(
        write_only=True, required=False, allow_null=True, min_value=1, label=_('Revision'),
        help_text=_('The published template revision to run; the latest one when empty'),
    )
    # `resource_id` lets the UI link to the template, script or project of the revision.
    template_revision = ObjectRelatedField(
        read_only=True, attrs=('id', 'version', 'resource_id', 'code_version'), label=_('Template revision'),
    )
    script_revision = ObjectRelatedField(
        read_only=True, attrs=('id', 'version', 'resource_id'), label=_('Script revision'),
    )
    # `commit` is the commit of a Git project revision, else null.
    project_revision = ObjectRelatedField(
        read_only=True, attrs=('id', 'version', 'resource_id', 'commit'), label=_('Project revision'),
    )
    inventory_revision = ObjectRelatedField(
        read_only=True, attrs=('id', 'version', 'resource_id'), label=_('Inventory revision'),
    )

    class Meta:
        model = JobExecution
        read_only_fields = ["id", "workspace_id", "task_id", "timedelta", "time_cost", "queue_time", "can_stop",
                            'is_finished', 'status', 'date_start', 'date_finished',
                            'date_created', 'is_success', 'job_type',
                            'summary', 'material', 'creator_display', 'trigger',
                            'retry_of', 'retry_scope', 'host_counts', 'rerun', 'playbook_entry',
                            'template_revision', 'script_revision', 'project_revision', 'inventory_revision',
                            'is_draft_run', 'bindings']
        fields = read_only_fields + [
            "job_template", "parameters", "creator", "run_options", "draft", "revision", "preview_hash",
        ]
        extra_kwargs = {
            "task_id": {
                "label": _("Task id"),
            },
            "bindings": {
                "help_text": _('The credentials and variable sets the run used: ids, names and kinds'),
            },
            "job_template": {
                "label": _("Job"),
                "required": False,
                "allow_null": False,
            }
        }

    def get_host_counts(self, obj) -> dict | None:
        view = self.context.get('view')
        if getattr(view, 'action', None) != 'retrieve':
            return None
        counts = dict.fromkeys(JobHostStatus.values, 0)
        for status in obj.hosts.values_list('status', flat=True):
            counts[status] = counts.get(status, 0) + 1
        return counts

    def get_rerun(self, obj: JobExecution) -> dict | None:
        view = self.context.get('view')
        request = self.context.get('request')
        if getattr(view, 'action', None) != 'retrieve' or request is None:
            return None
        failed = len(obj.failed_host_names())
        allowed = obj.is_finished and can_rerun_execution(obj, request.user)
        from ops.revisions import execution_parameter_definitions
        secrets = []
        if allowed:
            latest = request.query_params.get('rerun_revision') == 'latest'
            try:
                definitions = execution_parameter_definitions(obj, latest=latest)
            except ParameterError:
                return {'all': False, 'failed': False, 'failed_hosts': failed, 'secrets': []}
            secrets = secret_names_to_ask(definitions, obj.parameters)
        return {'all': allowed, 'failed': allowed and failed > 0, 'failed_hosts': failed, 'secrets': secrets}

    def validate_job_template(self, job_obj):
        # Team workspace jobs are shared: the view checks the workspace run role.
        if job_obj.team_workspace is None and job_obj.creator != self.context['request'].user:
            raise serializers.ValidationError(_("You do not have permission for the current job."))
        return job_obj

    def validate_parameters(self, parameters):
        # Only names here; values are checked against the job's definitions in validate().
        return self.transform_parameters(parameters)

    def transform_parameters(self, parameters):
        return {prefixed(str(key)): value for key, value in (parameters or {}).items()}

    @staticmethod
    def get_job_variables(job, revisions: dict | None = None):
        from ops.revisions import run_parameter_definitions
        return run_parameter_definitions(job, revisions or {})

    def resolve_revisions(self, attrs: dict) -> None:
        """Pick what the run uses: a published revision, or the draft for editors."""
        from ops.revisions import resolve_run_revisions, revision_job
        draft = attrs.pop('draft', False)
        version = attrs.pop('revision', None)
        job = attrs.get('job_template')
        if job is None or job.pk is None:
            return
        if draft and job.is_revisioned:
            user = self.context['request'].user
            team = job.team_workspace
            allowed = has_workspace_perm(team, user, WorkspaceAction.edit) if team else job.creator_id == user.id
            if not allowed:
                raise serializers.ValidationError({'draft': _('Only editors of the job may run its draft')})
        attrs.update(resolve_run_revisions(job, draft=draft, version=version))
        self.run_job = revision_job(job, attrs)

    def update_parameters(self, attrs: dict) -> None:
        job = attrs.get('job_template')
        try:
            variables = self.get_job_variables(job, attrs)
            parameters, secrets = resolve_run_parameters(
                variables, attrs.get('parameters') or {},
                extra_allowed=job is None or not job.is_quick_command,
            )
        except ParameterError as e:
            raise serializers.ValidationError({'parameters': e.args[0]})
        attrs['parameters'] = parameters
        attrs['secret_parameters'] = secrets or None

    def validate_job(self, job_obj):
        return self.validate_job_template(job_obj)

    def validate(self, attrs: dict) -> dict:
        if self.instance is None and attrs.get('job_template') is None:
            raise serializers.ValidationError(
                {'job_template': [ErrorDetail(str(_('This field is required.')), code='required')]}
            )
        self.resolve_revisions(attrs)
        job = getattr(self, 'run_job', None) or attrs.get('job_template')
        if job is not None:
            attrs['run_options'] = merge_run_options(job.run_options, attrs.get('run_options'), job.type)
            expected = attrs.pop('preview_hash', None)
            if expected is not None:
                # A changed script can require inputs the confirmed form never displayed.
                preview = build_run_preview(job, attrs, attrs['run_options'], self.context['request'].user)
                attrs['confirmed_targets'] = check_run_preview(preview, expected)
            else:
                job.run_target_group(attrs['run_options'])
        self.update_parameters(attrs)
        return super().validate(attrs)


class JobExecutionHostSerializer(serializers.ModelSerializer):
    status = LabeledChoiceField(choices=JobHostStatus.choices, read_only=True, label=_('Status'))
    asset = ObjectRelatedField(read_only=True, attrs=('id', 'name', 'address'), label=_('Asset'))

    class Meta:
        model = JobExecutionHost
        fields = read_only_fields = [
            'id', 'execution', 'asset', 'host', 'address', 'status',
            'ok', 'changed', 'failures', 'dark', 'skipped', 'rescued', 'ignored',
            'date_start', 'date_finished', 'duration', 'error', 'tasks_dropped',
        ]


class JobExecutionHostDetailSerializer(JobExecutionHostSerializer):
    class Meta(JobExecutionHostSerializer.Meta):
        fields = read_only_fields = JobExecutionHostSerializer.Meta.fields + ['tasks']


class JobExecutionRetrySerializer(serializers.Serializer):
    parameters = serializers.DictField(required=False, write_only=True)
    run_options = RunOptionsField()
    preview_hash = serializers.CharField(write_only=True, required=False, max_length=64)
    revision = serializers.ChoiceField(
        choices=[('source', _('Same revision')), ('latest', _('Latest revision'))], default='source',
        label=_('Revision'),
        help_text=_('Reuse the original version, inputs and options, or use the latest published job and its defaults'),
    )
    scope = serializers.ChoiceField(
        choices=JobRetryScope.choices, default=JobRetryScope.failed, label=_('Retry scope'),
        help_text=_('Run on all selected hosts or only those that failed or were unreachable in the original run'),
    )
    secrets = serializers.DictField(
        child=serializers.CharField(allow_blank=True, trim_whitespace=False, max_length=4096),
        required=False, default=dict, write_only=True, label=_('Secret parameters'),
        help_text=_('Values of secret parameters given at run time; the execution does not keep them'),
    )


def can_rerun_execution(execution: JobExecution, user) -> bool:
    """Whether the user may run the job of the execution again (the retry API checks
    the same and the login ACLs of personal jobs)."""
    job = execution.job_template
    if job is None or job.type not in (Types.adhoc, Types.playbook):
        return False
    if not user.has_perm('ops.add_jobexecution'):
        return False
    workspace = job.team_workspace
    if workspace is not None:
        return has_workspace_perm(workspace, user, WorkspaceAction.run)
    return job.creator_id == user.id
