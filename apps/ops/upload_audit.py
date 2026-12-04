import json
import logging
import posixpath
from collections import Counter

from django.conf import settings
from django.core.files import File
from django.core.files.storage import default_storage
from django.db import transaction

from audits.const import OperateChoices
from audits.models import FTPLog
from common.utils import validate_ip

logger = logging.getLogger(__name__)


def archive_upload(log, source, limit):
    if limit <= 0 or source.stat().st_size >= limit:
        return
    try:
        with source.open('rb') as stream, transaction.atomic():
            _, error = log.save_file_to_storage(File(stream, name=source.name))
            if error:
                raise error
            log.has_file = True
            log.save(update_fields=['has_file'])
    except Exception:
        default_storage.delete(log.filepath)
        raise


def record_upload_results(execution, targets, source_dir, filenames, destination, outcomes):
    limit = settings.FTP_FILE_MAX_STORE * 1024 * 1024
    parameters = execution.parameters or {}
    if isinstance(parameters, str):
        parameters = json.loads(parameters)
    remote_addr = parameters.get('upload_remote_addr')
    if not isinstance(remote_addr, str) or len(remote_addr) > 128 or not validate_ip(remote_addr):
        remote_addr = None
    issues = Counter()
    for filename in filenames:
        for host, (asset, address, account) in targets.items():
            success = outcomes.get((host, filename), outcomes.get((host, None)))
            if success is None:
                issues['unconfirmed'] += 1
                logger.warning('Unconfirmed upload: execution=%s host=%s file=%r', execution.id, host, filename)
                continue
            try:
                with transaction.atomic():
                    log = FTPLog.objects.create(
                        org_id=execution.org_id, user=str(execution.creator or '')[:128],
                        remote_addr=remote_addr, asset=f'{asset}({address})'[:768], account=account[:128],
                        session=str(execution.id), operate=OperateChoices.upload,
                        filename=posixpath.join(destination, filename)[:1024], is_success=success,
                    )
                archive_upload(log, source_dir / filename, limit)
            except Exception:
                issues['errors'] += 1
                logger.exception('Upload audit failed: execution=%s host=%s file=%r', execution.id, host, filename)
    return dict(issues)
