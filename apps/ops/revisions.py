"""Script, project and inventory releases, and automatic job history.

Job snapshots freeze the settings used by executions. The trigger lives on the
job independently. Inline code has its own counter inside the job snapshot.

Revision content is canonical JSON. Content builders take duck-typed objects so the
data migration can use them with historical models.
"""
import copy
import difflib
import hashlib
import json
import os
import shutil
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Iterable

from django.db import transaction
from django.utils.crypto import salted_hmac
from django.utils.translation import gettext, gettext_lazy as _
from rest_framework.exceptions import ValidationError

from ops.const import FieldType, ProjectSourceType, RevisionResourceType, Types
from ops.models import (
    Inventory, JobTemplate, Project, ResourceRevision, Script, Variable,
)
from ops.models.revision import project_revision_dir
from ops.credentials import BindingError, binding_ids, inventory_resources, set_inventory_bindings

if TYPE_CHECKING:
    from ops.models import JobExecution
    from ops.project_manifest import ProjectManifest
    from users.models import User

__all__ = [
    'PARAMETER_FIELDS', 'parameter_definitions', 'ParameterDefinition', 'content_hash',
    'script_content', 'project_content', 'job_template_content', 'job_edit_hash', 'inventory_content', 'draft_content',
    'canonical_targets',
    'has_unpublished_changes', 'publish', 'revert_draft', 'get_revision', 'diff_revisions',
    'resolve_run_revisions', 'draft_project_revision', 'run_content', 'revision_job', 'execution_job', 'run_parameter_definitions',
    'execution_parameter_definitions', 'merge_parameter_definitions', 'snapshot_project_files', 'project_view',
]

PARAMETER_FIELDS = ('name', 'var_name', 'type', 'required', 'default_value', 'tips', 'group', 'extra_args')
# Projects larger than this cannot be published.
MAX_PROJECT_FILES = 5000
MAX_PROJECT_BYTES = 200 * 1024 * 1024
# Bounds of the unified diffs returned by the diff API.
DIFF_MAX_FILE_BYTES = 256 * 1024
DIFF_MAX_LINES = 5000
JOB_CONTENT_FIELDS = (
    'type', 'module', 'args', 'chdir', 'timeout', 'playbook_entry', 'runas', 'runas_policy', 'run_options',
)
DRAFT = 'draft'


class RevisionError(ValidationError):
    pass


# ---------------------------------------------------------------- content


def content_hash(content: dict) -> str:
    data = json.dumps(content, sort_keys=True, separators=(',', ':'), ensure_ascii=False, default=str)
    return hashlib.sha256(data.encode('utf-8')).hexdigest()


def parameter_definitions(variables: Iterable[Any]) -> list[dict]:
    """The parameter definitions of Variable rows, in their order.

    Secret default values are not part of a revision: they are credentials, read from
    the resource's Variable rows when a run starts, so rotating them needs no publish.
    """
    items = sorted(variables, key=lambda v: (v.date_created, str(v.id)))
    return [{f: getattr(v, f) for f in PARAMETER_FIELDS} for v in items]


@dataclass
class ParameterDefinition:
    """A published parameter, with the attributes ops.parameters expects of a Variable."""
    name: str = ''
    var_name: str = ''
    type: str = FieldType.text
    required: bool = False
    default_value: str | None = None
    tips: str = ''
    group: str = ''
    extra_args: dict = field(default_factory=dict)
    secret_default: str | None = None

    @classmethod
    def from_dict(cls, data: dict, secret_default: str | None = None) -> 'ParameterDefinition':
        return cls(
            name=data.get('name') or '', var_name=data.get('var_name') or '',
            type=data.get('type') or FieldType.text, required=bool(data.get('required')),
            default_value=data.get('default_value'), tips=data.get('tips') or '', group=data.get('group') or '',
            extra_args=data.get('extra_args') or {}, secret_default=secret_default,
        )

    @property
    def is_secret(self) -> bool:
        return self.type == FieldType.secret

    @property
    def has_secret_default(self) -> bool:
        return self.is_secret and bool(self.secret_default)

    @property
    def form_data(self) -> dict:
        return Variable.form_data.fget(self)  # type: ignore[union-attr]


def script_content(script: Any, variables: Iterable[Any]) -> dict:
    return {
        'module': script.module or '', 'args': script.args or '', 'comment': script.comment or '',
        'parameters': parameter_definitions(variables),
    }


def _project_files(work_dir: str, known: dict | None = None, known_stats: dict | None = None,
                   limits: tuple[int, int] = (MAX_PROJECT_FILES, MAX_PROJECT_BYTES)) -> tuple[dict, dict]:
    """Map the regular files under `work_dir` to their SHA-256, and to (size, mtime).

    Files whose size and mtime match `known_stats` reuse the hash in `known`. Symlinks
    are refused, and so are projects over the size limits (files, bytes).
    """
    max_files, max_bytes = limits
    files: dict[str, str] = {}
    stats: dict[str, list[int]] = {}
    if not os.path.isdir(work_dir) or os.path.islink(work_dir):
        return files, stats
    known = known or {}
    known_stats = known_stats or {}
    total = 0
    for root, dirs, names in os.walk(work_dir):
        dirs.sort()
        for name in list(dirs):
            if os.path.islink(os.path.join(root, name)):
                raise RevisionError({'files': _('Projects with symbolic links cannot be published')})
        for name in sorted(names):
            path = os.path.join(root, name)
            relative = os.path.relpath(path, work_dir).replace(os.sep, '/')
            if os.path.islink(path):
                raise RevisionError({'files': _('Projects with symbolic links cannot be published')})
            if not os.path.isfile(path):
                continue
            st = os.stat(path)
            total += st.st_size
            if len(files) >= max_files or total > max_bytes:
                raise RevisionError({'files': _('The project is too large to publish')})
            stat = [st.st_size, st.st_mtime_ns]
            if relative in known and known_stats.get(relative) == stat:
                files[relative] = known[relative]
            else:
                digest = hashlib.sha256()
                with open(path, 'rb') as f:
                    for chunk in iter(lambda: f.read(1024 * 1024), b''):
                        digest.update(chunk)
                files[relative] = digest.hexdigest()
            stats[relative] = stat
    return files, stats


def project_content(project: Any, variables: Iterable[Any], work_dir: str,
                    previous: ResourceRevision | None = None) -> tuple[dict, dict]:
    """The content of a project draft and the stats of its files.

    Git projects add the repository and the commit the draft was synced from, and take
    the size limits of a sync.
    """
    is_git = getattr(project, 'source_type', ProjectSourceType.builtin) == ProjectSourceType.git
    limits = (MAX_PROJECT_FILES, MAX_PROJECT_BYTES)
    if is_git:
        from django.conf import settings
        limits = (max(MAX_PROJECT_FILES, int(settings.OPS_GIT_MAX_FILES) + 1),
                  max(MAX_PROJECT_BYTES, int(settings.OPS_GIT_MAX_SIZE_MB) * 1024 * 1024))
    files, stats = _project_files(
        work_dir,
        known=(previous.content or {}).get('files') if previous else None,
        known_stats=previous.file_stats if previous else None,
        limits=limits,
    )
    content: dict[str, Any] = {
        'comment': project.comment or '', 'parameters': parameter_definitions(variables), 'files': files,
    }
    # Keep the hashes of existing Playbook revisions stable.
    if getattr(project, 'kind', 'playbook') == 'script':
        content['kind'] = 'script'
    if getattr(project, 'default_entry', ''):
        content['default_entry'] = project.default_entry
    if is_git:
        content['git'] = {
            'url': project.git_url, 'ref_type': project.git_ref_type, 'ref': project.git_ref,
            'commit': project.git_commit,
        }
    return content, stats


def inventory_content(inventory: Any) -> dict:
    from ops.targets import normalize_definition
    content: dict[str, Any] = dict(normalize_definition(inventory.definition))
    content['comment'] = inventory.comment or ''
    variable_sets, credentials = binding_ids(inventory)
    if variable_sets:
        content['variable_sets'] = variable_sets
    if credentials:
        content['credentials'] = credentials
    return content


def canonical_targets(groups: Any, target_vars: Any) -> dict:
    """The groups and vars of inline targets in their one spelling (see ops.targets)."""
    from ops.targets import canonical_definition
    definition = canonical_definition({'groups': groups or [], 'vars': target_vars or {}})
    return {'groups': definition['groups'], 'vars': definition['vars']}


def inventory_definition(content: dict | None) -> dict:
    """The target definition in the content of an inventory revision."""
    content = content or {}
    keys = ('assets', 'nodes', 'groups', 'vars', 'ranges', 'default_account')
    return {key: content[key] for key in keys if key in content}


def is_inline(content: dict) -> bool:
    return content.get('type') == Types.adhoc and not content.get('script') and not content.get('project')


def inline_signature(content: dict) -> tuple:
    # Values, labels and help text can change without changing the input contract.
    rules = [(v.get('var_name'), v.get('type'), v.get('required'), v.get('extra_args'))
             for v in content.get('parameters', ())]
    return content.get('module'), content.get('args'), rules


def job_template_content(job: Any, variables: Iterable[Any]) -> dict:
    content: dict[str, Any] = {f: getattr(job, f) for f in JOB_CONTENT_FIELDS}
    content.update(name=job.name, comment=job.comment)
    if getattr(job, 'hooks', None):
        content['hooks'] = job.hooks
    if getattr(job, 'input_bindings', None):
        content['input_bindings'] = job.input_bindings
    content['args'] = content['args'] or ''
    content['chdir'] = content['chdir'] or ''
    content['run_options'] = content['run_options'] or {}
    content['script'] = str(job.script_id) if getattr(job, 'script_id', None) else None
    content['script_revision'] = getattr(job, 'script_revision', None)
    content['project'] = str(job.project_id) if job.project_id else None
    content['project_revision'] = getattr(job, 'project_revision', None)
    content['assets'] = sorted(str(pk) for pk in (a.pk for a in job.assets.all()))
    content['nodes'] = sorted(str(pk) for pk in (n.pk for n in job.nodes.all()))
    content['parameters'] = parameter_definitions(variables)
    # Groups and vars of the inline targets, and the inventory: left out when empty, so
    # templates published before inventories existed keep their content hash.
    groups, target_vars = getattr(job, 'target_groups', None) or [], getattr(job, 'target_vars', None) or {}
    if groups or target_vars:
        content['targets'] = canonical_targets(groups, target_vars)
    if getattr(job, 'target_ranges', None):
        content.setdefault('targets', {})['ranges'] = job.target_ranges
    if getattr(job, 'account_mode', 'inherit') != 'inherit':
        content['account_mode'] = job.account_mode
        if job.account_mode == 'inventory':
            # An inventory job has no independent username or fallback policy.
            del content['runas'], content['runas_policy']
    if getattr(job, 'account_overrides', None):
        content['account_overrides'] = job.account_overrides
    if getattr(job, 'target_group', None):
        content['target_group'] = job.target_group
    if getattr(job, 'inventory_id', None):
        if getattr(job, 'inventory_credentials', None):
            content['inventory_credentials'] = sorted(job.inventory_credentials)
        content['inventory'] = str(job.inventory_id)
        content['inventory_revision'] = getattr(job, 'inventory_revision', None)
    # References only: runs read the current values. Left out when empty, so templates
    # published before bindings existed keep their content hash.
    variable_sets, credentials = binding_ids(job)
    if variable_sets:
        content['variable_sets'] = variable_sets
    if credentials:
        content['credentials'] = credentials
    if is_inline(content):
        latest = getattr(job, 'latest_revision', None)
        previous = latest.content if latest else {}
        if latest and not is_inline(previous):
            # Returning to inline code after using a shared script.
            previous = revisions_of(job).filter(content__code_version__isnull=False).order_by(
                '-version').values_list('content', flat=True).first() or {}
        version = previous.get('code_version', 1)
        if previous and inline_signature(content) != inline_signature(previous):
            version += 1
        content['code_version'] = version
    return content


def variables_of(resource: Any) -> list[Variable]:
    return list(resource.variable.all())


def job_edit_hash(job: JobTemplate) -> str:
    """Guard both forms, including changes to a legacy unsaved schedule."""
    variables = variables_of(job)
    digest = content_hash({
        'id': job.pk, 'latest': job.latest_revision_id, 'schedule': job.published_schedule,
        'timezone': job.schedule_timezone,
        'legacy_plan': job.draft_schedule, 'active': job.is_periodic,
        'owner': job.owner_id, 'run_as': job.run_as, 'draft': job_template_content(job, variables),
        'secrets': {str(v.pk): v.secret_default for v in variables if v.is_secret},
    })
    # Secret defaults never enter published content or a client-verifiable digest.
    return salted_hmac('ops.job.edit', digest, algorithm='sha256').hexdigest()


def draft_content(resource: Any) -> tuple[dict, dict]:
    """The content a publish would freeze now, and project file stats."""
    if isinstance(resource, Inventory):
        return inventory_content(resource), {}
    variables = variables_of(resource)
    if isinstance(resource, Script):
        return script_content(resource, variables), {}
    if isinstance(resource, Project):
        return project_content(resource, variables, resource.draft_dir, previous=resource.latest_revision)
    return job_template_content(resource, variables), {}


def _latest_hash(resource: Any, latest: ResourceRevision) -> str:
    if isinstance(resource, JobTemplate):
        # Older snapshots bundled the schedule but didn't include job metadata.
        content = dict(latest.content)
        content.pop('schedule', None)
        content.setdefault('name', resource.name)
        content.setdefault('comment', resource.comment)
        if is_inline(content):
            content.setdefault('code_version', 1)
        return content_hash(content)
    return latest.content_hash


def has_unpublished_changes(resource: Any) -> bool:
    if isinstance(resource, Project) and resource.is_git:
        # Only syncs publish Git projects; the draft is the last sync.
        return False
    latest = resource.latest_revision
    if latest is None:
        return True
    try:
        content, _stats = draft_content(resource)
    except ValidationError:
        return True
    return content_hash(content) != _latest_hash(resource, latest)


# ---------------------------------------------------------------- project files


def snapshot_project_files(work_dir: str, dest: str, files: dict, previous_dir: str | None = None,
                           previous_files: dict | None = None) -> None:
    """Copy the files of `files` from `work_dir` to a new directory `dest`.

    Files unchanged since the previous revision are hard-linked from its snapshot
    when the file system allows it. The copy is checked against the hashes, so a
    file changed during the publish fails it.
    """
    if os.path.lexists(dest):
        raise RevisionError({'files': _('The revision files already exist')})
    tmp = f'{dest}.tmp-{uuid.uuid4().hex[:8]}'
    os.makedirs(tmp, mode=0o750)
    try:
        previous_files = previous_files or {}
        for relative, digest in files.items():
            src = os.path.join(work_dir, relative)
            target = os.path.join(tmp, relative)
            os.makedirs(os.path.dirname(target), exist_ok=True)
            old = os.path.join(previous_dir, relative) if previous_dir else ''
            if old and previous_files.get(relative) == digest and os.path.isfile(old) and not os.path.islink(old):
                try:
                    os.link(old, target)
                    continue
                except OSError:
                    pass
            if os.path.islink(src) or not os.path.isfile(src):
                raise RevisionError({'files': _('The project files changed while publishing')})
            shutil.copyfile(src, target)
            with open(target, 'rb') as f:
                if hashlib.sha256(f.read()).hexdigest() != digest:
                    raise RevisionError({'files': _('The project files changed while publishing')})
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        os.rename(tmp, dest)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


def replace_tree(src: str, dest: str) -> None:
    """Replace the directory `dest` with a copy of `src`."""
    tmp = f'{dest}.revert-{uuid.uuid4().hex[:8]}'
    if os.path.isdir(src):
        shutil.copytree(src, tmp, symlinks=False)
    else:
        os.makedirs(tmp)
    old = f'{dest}.old-{uuid.uuid4().hex[:8]}'
    if os.path.lexists(dest):
        os.rename(dest, old)
    os.rename(tmp, dest)
    shutil.rmtree(old, ignore_errors=True)


def project_view(project: Project, revision: ResourceRevision | None) -> Project:
    """The project as of `revision`: its work_dir is the revision snapshot."""
    if revision is None:
        return project
    view = copy.copy(project)
    view.default_entry = (revision.content or {}).get('default_entry', '')
    view._snapshot_dir = revision.snapshot_dir  # type: ignore[attr-defined]
    return view


# ---------------------------------------------------------------- publish and revert


def resource_model(resource_type: str) -> type:
    return {
        RevisionResourceType.script: Script, RevisionResourceType.project: Project,
        RevisionResourceType.job_template: JobTemplate, RevisionResourceType.inventory: Inventory,
    }[RevisionResourceType(resource_type)]


def revisions_of(resource: Any):
    return ResourceRevision.objects.filter(resource_type=resource.revision_type, resource_id=resource.pk)


def get_revision(resource: Any, version: int | str | None) -> ResourceRevision | None:
    if version in (None, '', 'latest'):
        return resource.latest_revision
    try:
        number = int(version)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise RevisionError({'revision': _('Invalid revision')})
    return revisions_of(resource).filter(version=number).first()


def publish(resource: Any, user: 'User | None', changelog: str = '', *,
            manifest: 'ProjectManifest | None' = None) -> tuple[ResourceRevision, bool]:
    """Publish the draft; returns the revision and whether it is new."""
    model = type(resource)
    with transaction.atomic():
        # Lock the resource so concurrent publishes get distinct versions.
        locked = model.objects.select_for_update().get(pk=resource.pk)
        latest = locked.latest_revision
        content, stats = draft_content(locked)
        if manifest is not None:
            # Keep the manual definitions intact for older revisions and repositories
            # that later remove the manifest. A commit owns only its declarations.
            content['manifest'] = manifest.metadata
            content['parameters'] = manifest.parameters
        digest = content_hash(content)
        if latest is not None and latest.content_hash == digest:
            return latest, False
        version = _next_version(locked)
        if isinstance(locked, Project):
            if locked.default_entry or locked.kind == 'script':
                from ops.playbook_entry import project_entries
                _default, entries = project_entries(locked.draft_dir, locked.kind, locked.default_entry)
                if not entries or (locked.default_entry and not any(e['is_default'] for e in entries)):
                    raise RevisionError({'default_entry': _('Choose an existing entry file')})
            snapshot_project_files(
                locked.draft_dir, project_revision_dir(locked.pk, version), content['files'],
                previous_dir=latest.snapshot_dir if latest else None,
                previous_files=(latest.content or {}).get('files') if latest else None,
            )
        revision = _record_revision(locked, content, user, version, digest, changelog, stats)
        if isinstance(locked, JobTemplate) and locked.is_periodic:
            from ops.job_schedule import validate_schedule
            validate_schedule(locked)
            if latest is None:
                locked.set_period_schedule()
    resource.latest_revision = revision
    return revision, True


def _next_version(resource: Any) -> int:
    return (revisions_of(resource).order_by('-version').values_list('version', flat=True).first() or 0) + 1


def _record_revision(resource: Any, content: dict, user: 'User | None', version: int,
                     digest: str, changelog: str, stats: dict) -> ResourceRevision:
    # Caller holds the row lock. Updating the pointer must not generate another history row.
    revision = ResourceRevision.objects.create(
        resource_type=resource.revision_type, resource_id=resource.pk, version=version, content=content,
        content_hash=digest, changelog=changelog or '', file_stats=stats, creator=user,
        created_by=str(user) if user else '', updated_by=str(user) if user else '',
    )
    type(resource).objects.filter(pk=resource.pk).update(latest_revision=revision)
    resource.latest_revision = revision
    return revision


def update_active_settings(job: JobTemplate, user: 'User', changes: dict) -> None:
    """Patch a locked job's saved snapshot without activating any legacy draft."""
    if not job.latest_revision:
        raise UnavailableRevision()
    previous = job.latest_revision.content
    content = {**previous, **changes}
    if content == previous:
        return
    content.pop('schedule', None)
    _record_revision(job, content, user, _next_version(job), content_hash(content), '', {})


def pin_schedule_code(job: JobTemplate, user: 'User') -> None:
    """Pin the active code when enabling a schedule, without applying an old draft."""
    if not job.latest_revision:
        raise UnavailableRevision()
    content = job.latest_revision.content
    from ops.job_schedule import job_source
    for kind in ('script', 'project'):
        key = f'{kind}_revision'
        if not content.get(kind) or content.get(key):
            continue
        resource = job_source(job, kind)
        if not resource or not resource.latest_revision:
            raise UnavailableRevision()
        source = resource.latest_revision
        if str(getattr(job, f'{kind}_id')) == content[kind] and not getattr(job, key):
            setattr(job, key, source.version)
            JobTemplate.objects.filter(pk=job.pk).update(**{key: source.version})
        update_active_settings(job, user, {key: source.version})
        return


def restore_parameters(resource: Any, definitions: list[dict], user: 'User | None') -> None:
    """Make the resource's Variable rows match `definitions`, keeping secret defaults."""
    parent = {
        RevisionResourceType.script: 'script', RevisionResourceType.project: 'project',
        RevisionResourceType.job_template: 'job_template',
    }[resource.revision_type]
    existing = {v.var_name: v for v in resource.variable.all()}
    for item in definitions:
        values = {f: item.get(f) for f in PARAMETER_FIELDS if f in item}
        values['extra_args'] = values.get('extra_args') or {}
        var = existing.get(item.get('var_name'))
        if var is None:
            Variable.objects.create(creator=user, **values, **{parent: resource})
        else:
            for key, value in values.items():
                setattr(var, key, value)
            if var.type != FieldType.secret:
                var.secret_default = None
            var.save()
    names = [item.get('var_name') for item in definitions]
    Variable.objects.filter(**{parent: resource}).exclude(var_name__in=names).delete()


def revert_draft(resource: Any, revision: ResourceRevision, user: 'User | None') -> None:
    """Replace the draft with the content of `revision`."""
    content = revision.content or {}
    with transaction.atomic():
        if isinstance(resource, Script):
            resource.module = content.get('module', resource.module)
            resource.args = content.get('args', '')
            resource.comment = content.get('comment', '')
            resource.save()
        elif isinstance(resource, Project):
            resource.default_entry = content.get('default_entry', '')
            resource.comment = content.get('comment', '')
            resource.save()
            replace_tree(revision.snapshot_dir, resource.draft_dir)
        elif isinstance(resource, Inventory):
            # Assets, nodes, labels and platforms deleted since stay as ids; runs skip them.
            try:
                set_inventory_bindings(resource, *inventory_resources(resource, content))
            except BindingError as exc:
                raise RevisionError({'revision': str(exc)})
            resource.definition = inventory_definition(content)
            resource.comment = content.get('comment', '')
            resource.save()
            return
        else:
            # Never restore an old target, account, binding or schedule. Only the
            # command and its input declarations belong to an inline code version.
            if not is_inline(content) or not is_inline(job_template_content(resource, variables_of(resource))):
                raise RevisionError({'version': _('Invalid job type')})
            if has_unpublished_changes(resource):
                raise RevisionError({'version': _('Invalid data')})
            resource.module, resource.args = content['module'], content['args']
            defaults = {v.var_name: v for v in variables_of(resource)}
            definitions = []
            for item in content.get('parameters', []):
                var = defaults.get(item['var_name'])
                if var and var.type == item['type']:
                    item = {**item, 'default_value': var.default_value}
                definitions.append(item)
            resource.save()
            restore_parameters(resource, definitions, user)
            resource.refresh_from_db()
            from ops.serializers.job import JobTemplateSerializer
            JobTemplateSerializer(instance=resource).validate_bindings({'module': resource.module, 'type': resource.type})
            publish(resource, user)
            return
        restore_parameters(resource, content.get('parameters', []), user)


# ---------------------------------------------------------------- diff


def _unified(old: str, new: str, old_name: str, new_name: str, budget: list[int]) -> str:
    if budget[0] <= 0:
        return ''
    lines = []
    for line in difflib.unified_diff(
        old.splitlines(keepends=True), new.splitlines(keepends=True), old_name, new_name,
    ):
        # A last line without a newline would run into the next one; mark it like git.
        if not line.endswith('\n'):
            line += '\n\\ No newline at end of file\n'
        lines.append(line)
    if len(lines) > budget[0]:
        lines = lines[:budget[0]] + ['... (truncated)\n']
    budget[0] -= len(lines)
    return ''.join(lines)


def _read_text(path: str | None) -> str | None:
    if not path or not os.path.isfile(path) or os.path.islink(path):
        return ''
    if os.path.getsize(path) > DIFF_MAX_FILE_BYTES:
        return None
    with open(path, 'rb') as f:
        data = f.read()
    if b'\0' in data:
        return None
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        return None


def _json_text(value: Any) -> str:
    if value is None:
        return ''
    return json.dumps(value, indent=2, ensure_ascii=False, default=str) + '\n'


def _field_order(key: str) -> tuple:
    # `groups.web` after `groups`, and before `nodes`; group fields in name order.
    head, _sep, rest = key.partition('.')
    return head, rest


def _diff_view(resource: Any, content: dict) -> dict:
    """Revision content to compare field by field: dicts with sorted keys, and target
    groups split into a field each (`groups.<name>`, `targets.groups.<name>`, `targets.vars`)
    so a change of one group shows as that group only."""
    from ops.targets import canonical, normalize_definition
    view = canonical(content or {})
    if isinstance(resource, Inventory):
        definition = normalize_definition(inventory_definition(view))
        view.update(definition)
        view.pop('groups', None)
        for group in definition['groups']:
            view[f"groups.{group['name']}"] = group
    elif isinstance(resource, JobTemplate):
        view.pop('code_version', None)
        view.pop('schedule', None)
        targets = view.pop('targets', None) or {}
        definition = normalize_definition({'groups': targets.get('groups'), 'vars': targets.get('vars')})
        for group in definition['groups']:
            view[f"targets.groups.{group['name']}"] = group
        if targets.get('ranges'):
            view['targets.ranges'] = targets['ranges']
        if definition['vars']:
            view['targets.vars'] = definition['vars']
    return view


def diff_revisions(resource: Any, from_version: str | None, to_version: str | None) -> dict:
    """Compare two revisions, or a revision and the draft (`draft`).

    `from` defaults to the latest revision and `to` to the draft. Returns the changed
    fields and, for projects, the changed files, with bounded unified diffs of text and
    of dict fields (as JSON with sorted keys). Target groups are fields of their own
    (see `_diff_view`); a field missing on one side is an addition or a removal.
    """
    def side(version: str | None, default: str) -> tuple[str, dict, str | None]:
        version = version or default
        if version == DRAFT:
            content, _stats = draft_content(resource)
            return DRAFT, content, resource.draft_dir if isinstance(resource, Project) else None
        revision = get_revision(resource, version)
        if revision is None:
            raise RevisionError({'revision': gettext('Revision {version} does not exist').format(version=version)})
        directory = revision.snapshot_dir if isinstance(resource, Project) else None
        content = revision.content or {}
        if isinstance(resource, JobTemplate) and 'name' not in content:
            content = {**content, 'name': resource.name, 'comment': resource.comment}
        return str(revision.version), content, directory

    old_name, old, old_dir = side(from_version, 'latest' if resource.latest_revision else DRAFT)
    new_name, new, new_dir = side(to_version, DRAFT)
    old, new = _diff_view(resource, old), _diff_view(resource, new)
    budget = [DIFF_MAX_LINES]
    fields = []
    for key in sorted(set(old) | set(new), key=_field_order):
        if key == 'files' or old.get(key) == new.get(key):
            continue
        item: dict[str, Any] = {'field': key, 'from': old.get(key), 'to': new.get(key)}
        if key == 'args':
            item['diff'] = _unified(old.get(key) or '', new.get(key) or '', f'{old_name}/args', f'{new_name}/args', budget)
        elif isinstance(item['from'], dict) or isinstance(item['to'], dict):
            item['diff'] = _unified(
                _json_text(item['from']), _json_text(item['to']), f'{old_name}/{key}', f'{new_name}/{key}', budget,
            )
        fields.append(item)
    data: dict[str, Any] = {'from': old_name, 'to': new_name, 'fields': fields}
    if isinstance(resource, Project):
        old_files, new_files = old.get('files') or {}, new.get('files') or {}
        files = []
        for path in sorted(set(old_files) | set(new_files)):
            if old_files.get(path) == new_files.get(path):
                continue
            status = 'added' if path not in old_files else 'removed' if path not in new_files else 'modified'
            entry: dict[str, Any] = {'path': path, 'status': status}
            old_text = _read_text(os.path.join(old_dir, path) if old_dir and path in old_files else None)
            new_text = _read_text(os.path.join(new_dir, path) if new_dir and path in new_files else None)
            if old_text is None or new_text is None:
                entry['binary'] = True
            else:
                entry['diff'] = _unified(old_text, new_text, f'{old_name}/{path}', f'{new_name}/{path}', budget)
            files.append(entry)
        data['files'] = files
    data['truncated'] = budget[0] <= 0
    return data


# ---------------------------------------------------------------- runs


def _latest_of(model: type, pk: Any, pinned: int | None, label: str) -> ResourceRevision:
    resource = model.objects.filter(pk=pk).select_related('latest_revision').first()
    if resource is None:
        raise RevisionError({'revision': gettext('The {resource} of the job no longer exists').format(resource=label)})
    revision = get_revision(resource, pinned)
    if revision is None:
        if pinned:
            message = gettext('Revision {version} of {resource} "{name}" does not exist')
        else:
            message = gettext('{resource} "{name}" has no published revision')
        raise RevisionError({'revision': message.format(version=pinned, resource=label, name=resource.name)})
    return revision


class UnavailableRevision(RevisionError):
    def __init__(self) -> None:
        super().__init__({'revision': gettext('The original job version is unavailable. Run the latest revision.')})


def run_content(revisions: dict, kind: str) -> dict | None:
    """Read the same immutable inputs for validation, execution and retries."""
    revision = revisions.get(f'{kind}_revision')
    if revision is not None:
        return revision.content or {}
    return (revisions.get('draft_snapshot') or {}).get(kind)


def draft_project_revision(job: JobTemplate) -> ResourceRevision | None:
    """The project version shared by the draft form and the submitted execution."""
    if job.project is None:
        return None
    if job.project_revision or job.project.is_git:
        return _latest_of(Project, job.project_id, job.project_revision, gettext('Playbook project'))
    return None


def _draft_revisions(job: JobTemplate) -> dict:
    # Reuse the published content format without publishing or storing secret defaults.
    snapshot = {'template': job_template_content(job, variables_of(job))}
    revisions: dict = {'is_draft_run': True, 'draft_snapshot': snapshot}
    if job.type == Types.adhoc and job.script is not None:
        snapshot['script'] = script_content(job.script, variables_of(job.script))
    if job.project is not None:
        revision = draft_project_revision(job)
        if revision is not None:
            revisions['project_revision'] = revision
        else:
            snapshot['project'], _ = project_content(job.project, variables_of(job.project), job.project.work_dir)
    if job.inventory is not None:
        # Inventory jobs preview and run the selected published version, even on Save and run.
        if job.account_mode == 'inventory':
            revisions['inventory_revision'] = _latest_of(
                Inventory, job.inventory_id, job.inventory_revision, gettext('Inventory'),
            )
        else:
            snapshot['inventory'] = inventory_content(job.inventory)
    return revisions


def resolve_run_revisions(job: JobTemplate, *, draft: bool = False, version: int | str | None = None) -> dict:
    """The revision fields of a new execution of `job`.

    Normal runs use the given or latest published template revision, and the script
    or project revision it pins, else their latest published one. Draft runs store
    the unpublished inputs on the execution itself.
    """
    if not job.is_revisioned:
        return {}
    if draft:
        return _draft_revisions(job)
    template_revision = get_revision(job, version)
    if template_revision is None:
        if version not in (None, '', 'latest'):
            raise RevisionError({'revision': gettext('Revision {version} does not exist').format(version=version)})
        raise RevisionError({'revision': gettext('The job has no published revision; publish it or run the draft')})
    content = template_revision.content or {}
    revisions: dict[str, Any] = {'template_revision': template_revision}
    if content.get('type') == Types.adhoc and content.get('script'):
        revisions['script_revision'] = _latest_of(
            Script, content['script'], content.get('script_revision'), gettext('Script'),
        )
    if content.get('project'):
        revisions['project_revision'] = _latest_of(
            Project, content['project'], content.get('project_revision'), gettext('Playbook project'),
        )
    if content.get('inventory'):
        revisions['inventory_revision'] = _latest_of(
            Inventory, content['inventory'], content.get('inventory_revision'), gettext('Inventory'),
        )
    return revisions


def revision_job(job: JobTemplate, revisions: dict) -> JobTemplate:
    """The template as a run with `revisions` sees it. Never saved."""
    content = run_content(revisions, 'template')
    project_revision = revisions.get('project_revision')
    if content is None and not job.script_id and not project_revision:
        return job
    view = copy.copy(job)
    view._revision_view = True  # type: ignore[attr-defined]
    if content is not None:
        # Deleted dependencies have SET_NULL revision links. Never fall back to
        # inline commands, current drafts or a different inventory in that case.
        for kind in ('script', 'project', 'inventory'):
            if kind == 'script' and content.get('type') != Types.adhoc:
                continue
            if content.get(kind) and run_content(revisions, kind) is None:
                raise UnavailableRevision()
        for f in JOB_CONTENT_FIELDS:
            if f in content:
                setattr(view, f, content[f])
        view.script_id = content.get('script')  # type: ignore[assignment]
        view.script_revision = content.get('script_revision')
        view.project_id = content.get('project')  # type: ignore[assignment]
        view.project_revision = content.get('project_revision')
        view._revision_targets = (content.get('assets', []), content.get('nodes', []))  # type: ignore[attr-defined]
        targets = content.get('targets') or {}
        view.target_ranges = targets.get('ranges') or []
        view.account_mode = content.get('account_mode', 'inherit')
        view.account_overrides = content.get('account_overrides') or []
        view._revision_target_extra = (targets.get('groups') or [], targets.get('vars') or {})  # type: ignore[attr-defined]
        view.target_group = content.get('target_group') or ''  # type: ignore[assignment]
        view.hooks = content.get('hooks') or []
        view.input_bindings = content.get('input_bindings') or {}
        view.inventory_credentials = content.get('inventory_credentials') or []
        view.inventory_id = content.get('inventory')  # type: ignore[assignment]
        view.inventory_revision = content.get('inventory_revision')
        if view.inventory_id:
            view._inventory_definition = inventory_definition(run_content(revisions, 'inventory'))  # type: ignore[attr-defined]
    if view.type == Types.adhoc and view.script_id:
        source = run_content(revisions, 'script')
        if source is not None:
            view.module, view.args = source.get('module', view.module), source.get('args', '')
        elif content is None:
            # Legacy executions without a snapshot.
            script = Script.objects.filter(pk=view.script_id).first()
            if script is not None:
                view.module, view.args = script.module, script.args
    if view.project_id:
        project = Project.objects.filter(pk=view.project_id).first()
        if project is None:
            message = gettext('The {resource} of the job no longer exists')
            raise RevisionError({'project': message.format(resource=gettext('Playbook project'))})
        source = run_content(revisions, 'project')
        if source is not None:
            project.default_entry = source.get('default_entry', '')
        view.project = project_view(project, project_revision)
        if view.type == Types.adhoc and project.kind == 'script':
            from ops.playbook_entry import PlaybookEntryError, read_script, script_module
            try:
                entry = view.project.resolve_entry(view.playbook_entry)
                view.args = read_script(view.project.work_dir, entry)
                view.module = view.module or script_module(entry)
                view.playbook_entry = entry
            except PlaybookEntryError as exc:
                raise RevisionError({'playbook_entry': str(exc)}) from exc
    return view


def execution_job(execution: 'JobExecution') -> JobTemplate | None:
    job = execution.job_template
    if job is None:
        return None
    # History rows lack the target relations required to reconstruct a run.
    if not execution.draft_snapshot and not execution.template_revision_id:
        if execution.job_version and job.version != execution.job_version:
            raise UnavailableRevision()
        if execution.is_draft_run and execution.material and execution.material != job.material:
            raise UnavailableRevision()
    return revision_job(job, execution.revisions)


def _secret_defaults(**owner: Any) -> dict[str, str | None]:
    return {
        v.var_name: v.secret_default
        for v in Variable.objects.filter(type=FieldType.secret, **owner).only('var_name', 'secret_default')
    }


def _snapshot_definitions(content: dict, **owner: Any) -> list:
    secrets = {} if content.get('manifest') else _secret_defaults(**owner)
    return [
        ParameterDefinition.from_dict(item, secrets.get(item.get('var_name')))
        for item in content.get('parameters', [])
    ]


def _source_parameter_definitions(job: JobTemplate, revisions: dict) -> list:
    """The parameters of the script or project the run uses, at its revision.

    Only previews and legacy runs without snapshots read live definitions.
    """
    content = run_content(revisions, 'template')
    job_type = content.get('type') if content is not None else job.type
    project_id = content.get('project') if content is not None else job.project_id
    if job_type == Types.playbook or project_id:
        source_id = project_id
        source, owner = run_content(revisions, 'project'), 'project_id'
    elif job_type == Types.adhoc:
        source_id = content.get('script') if content is not None else job.script_id
        source, owner = run_content(revisions, 'script'), 'script_id'
    else:
        return []
    if not source_id:
        return []
    if source is not None:
        return _snapshot_definitions(source, **{owner: source_id})
    return list(Variable.objects.filter(**{owner: source_id}))


def merge_parameter_definitions(inherited: Iterable[Any], own: Iterable[Any]) -> list:
    """Inherited definitions overridden by the template's own ones of the same name.

    An override replaces the whole definition (label, default, rules). Inherited ones
    keep their order; the template's other parameters follow.
    """
    own = list(own)
    by_name = {item.var_name: item for item in own}
    merged, overridden = [], set()
    for item in inherited:
        override = by_name.get(item.var_name)
        merged.append(override or item)
        if override is not None:
            overridden.add(item.var_name)
    merged.extend(item for item in own if item.var_name not in overridden)
    return merged


def run_parameter_definitions(job: JobTemplate | None, revisions: dict, *, bindings: Any = None) -> list:
    """The parameter definitions a run with `revisions` checks its values against:
    the referenced script's or project's, overridden by the template's own."""
    if job is None or job.pk is None:
        return []
    content = run_content(revisions, 'template')
    if content is None:
        own = list(Variable.objects.filter(job_template=job))
    else:
        own = _snapshot_definitions(content, job_template=job)
    from ops.job_inputs import prepare_inputs
    definitions = merge_parameter_definitions(_source_parameter_definitions(job, revisions), own)
    return prepare_inputs(job, revisions, definitions, bindings)


def execution_parameter_definitions(execution: 'JobExecution', *, latest: bool = False) -> list:
    job = execution.job_template
    if job is None:
        return []
    revisions = resolve_run_revisions(job) if latest else execution.revisions
    return run_parameter_definitions(job, revisions)


def revision_data(revision: ResourceRevision | None) -> dict | None:
    if revision is None:
        return None
    return {'id': str(revision.id), 'version': revision.version}

