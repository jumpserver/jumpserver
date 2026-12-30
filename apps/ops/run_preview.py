"""Compare the job inputs confirmed by the user with the ones about to run."""
from collections import Counter
from itertools import batched

from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError

from common.exceptions import JMSException
from ops.models import JobExecution, JobExecutionHost, JobTemplate
from ops.revisions import content_hash
from ops.targets import PREVIEW_MAX_HOSTS, TargetError, preview_targets as preview_target_hosts
from users.models import User


def build_run_preview(
        job: JobTemplate, revisions: dict, options: dict, user: User,
        retry_targets: dict[str, str | None] | None = None,
) -> dict:
    """Resolve the same inputs for confirmation and submission, including non-pinned dependencies."""
    try:
        definition = job.get_target_definition()
    except TargetError as e:
        raise ValidationError(e.detail)
    preview = preview_target_hosts(
        definition, workspace=job.team_workspace, user=job.creator or user,
        account_policy=job.runas_policy, account_prefer=job.runas, module=job.execution_module,
        account_mode=job.account_mode, account_overrides=job.account_overrides,
        target_group=job.run_target_group(options, definition), limit=options.get('limit'), full=True,
        retry_targets=retry_targets,
    )
    versions = {kind: revisions[kind + '_revision'].version for kind in ('template', 'inventory', 'project', 'script')
                if revisions.get(kind + '_revision')}
    snapshot = revisions.get('template_revision')
    if snapshot and snapshot.code_version:
        versions['code'] = snapshot.code_version
    hosts = preview['hosts']
    targets = {
        h['asset_id']: {key: h.get(key) for key in ('name', 'address', 'account', 'account_id', 'groups')}
        for h in hosts
    }
    signature = content_hash({
        'job': job.pk, 'versions': versions, 'draft': revisions.get('draft_snapshot'), 'options': options,
        'targets': targets,
    })
    return {
        **preview, 'hosts': hosts[:PREVIEW_MAX_HOSTS], 'preview_hash': signature,
        'confirmed_targets': targets, 'run_options': options, 'job_type': job.type,
        'target_group_choices': [g['name'] for g in definition.get('groups', [])]
        if (job.run_options or {}).get('prompt_target_group') and not job.target_group else [],
        'accounts': dict(Counter(host['account'] for host in hosts)),
        'versions': versions, 'check': bool(options.get('check')), 'draft': bool(revisions.get('is_draft_run')),
        'workspace_name': job.team_workspace.name if job.team_workspace else '', 'name': job.name,
        'inventory': job.inventory.name if job.inventory else '',
    }


def has_new_targets(source: JobExecution, targets: dict) -> bool:
    """Compare the full runnable set, including hosts beyond the preview page."""
    if not targets:
        return False
    if source.confirmed_targets is not None:
        return any(pk not in source.confirmed_targets for pk in targets)
    # A deleted asset leaves a row without an id. A replacement still needs a warning.
    hosts = JobExecutionHost.objects.filter(execution=source).order_by()
    if hosts.exists():
        return any(
            hosts.filter(asset_id__in=batch).values('asset_id').distinct().count() < len(batch)
            for batch in batched(targets, 1000)
        )
    if source.retry_targets and all(source.retry_targets.values()):
        return not targets.keys() <= set(source.retry_targets.values())
    # Legacy executions sometimes only recorded how many hosts ran.
    count = source.summary.get('target_count')
    return count is not None and len(targets) > count


def check_run_preview(preview: dict, expected: str) -> dict:
    if not preview['runnable'] or preview['required_error'] or expected != preview['preview_hash']:
        raise JMSException({
            'code': 'run_preview_changed',
            'detail': _('The job or targets changed. Review the run again.'),
        })
    return preview['confirmed_targets']
