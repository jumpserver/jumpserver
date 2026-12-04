"""Read-only FTP origins derived from terminal sessions and workbench uploads."""
from uuid import UUID

from django.db.models import CharField, Exists, OuterRef, Q, Value
from django.db.models.functions import Cast, Lower, Replace
from django.utils.translation import gettext_lazy as _

from audits.const import OperateChoices
from ops.const import Types
from ops.models import JobExecution
from orgs.utils import tmp_to_root_org
from terminal.const import LoginFrom
from terminal.models import Session

FTP_CATEGORY_CHOICES = [
    ('agent', _('Agent')),
    ('user', _('User operation')),
    ('unknown', _('Unknown')),
]


def filter_ftp_category(queryset, category):
    # Compare normalized text: malformed references simply do not match. This
    # avoids per-log UUID regex/casts and permits a hash join for large counts.
    queryset = queryset.alias(ftp_session_ref=Lower(Replace('session', Value('-'), Value(''))))
    ref = Lower(Replace(Cast('pk', CharField()), Value('-'), Value('')))
    match = {'ftp_session_ref': OuterRef('ftp_session_ref'), 'org_id': OuterRef('org_id')}
    with tmp_to_root_org():
        sessions = Session.objects.alias(ftp_session_ref=ref).filter(**match)
        if category == 'agent':
            return queryset.filter(Exists(sessions.filter(login_from=LoginFrom.AG)))
        uploads = JobExecution.objects.alias(ftp_session_ref=ref).filter(job_type=Types.upload_file, **match)
        batch = Q(operate=OperateChoices.upload) & Exists(uploads) & ~Exists(sessions)
        if category == 'user':
            users = sessions.filter(login_from__in=[v for v in LoginFrom.values if v != LoginFrom.AG])
            return queryset.filter(Exists(users) | batch)
        return queryset.exclude(Exists(sessions.filter(login_from__in=LoginFrom.values)) | batch)


def ftp_log_sources(logs):
    """Resolve sources in bulk for the displayed/exported page."""
    ids = {}
    for log in logs:
        try:
            reference = str(log.session).replace('-', '').lower()
            if len(reference) != 32:
                continue
            ids[log.pk] = UUID(hex=reference)
        except (ValueError, TypeError, AttributeError):
            continue
    if not ids:
        return {}
    with tmp_to_root_org():
        sessions = Session.objects.filter(pk__in=set(ids.values())).values_list(
            'pk', 'org_id', 'login_from'
        )
        sources = {(pk, str(org_id)): source for pk, org_id, source in sessions}
        result = {log.pk: sources.get((ids.get(log.pk), str(log.org_id))) for log in logs}
        unresolved = {
            log.pk: (ids[log.pk], str(log.org_id)) for log in logs
            if log.operate == OperateChoices.upload and log.pk in ids and (ids[log.pk], str(log.org_id)) not in sources
        }
        if unresolved:
            uploads = JobExecution.objects.filter(
                pk__in={pk for pk, _ in unresolved.values()}, job_type=Types.upload_file,
            ).values_list('pk', 'org_id')
            batches = {(pk, str(org_id)) for pk, org_id in uploads}
            result.update({pk: Types.upload_file for pk, ref in unresolved.items() if ref in batches})
    return result
