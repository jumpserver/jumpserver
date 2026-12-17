import logging
import posixpath
from pathlib import Path

from django.conf import settings
from django.core.files import File
from django.db import DatabaseError, transaction

from audits.const import OperateChoices
from audits.models import FTPLog
from ops.models import JobExecution

logger = logging.getLogger(__name__)


def archive_upload(log, source, limit):
    if limit <= 0:
        return
    try:
        with source.open('rb') as stream:
            file = File(stream, name=source.name)
            if file.size >= limit:
                return
            _, error = log.save_file_to_storage(file)
            if error:
                raise error
    except OSError:
        logger.exception('Unable to archive upload %s for audit record %s', source.name, log.pk)
        return
    log.has_file = True
    log.save(update_fields=['has_file'])


def record_upload_results(
    execution: JobExecution, targets: dict[str, tuple[str, str, str]], source_dir: Path,
    filenames: list[str], destination: str, succeeded: set[tuple[str, str]],
) -> None:
    limit = settings.FTP_FILE_MAX_STORE * 1024 * 1024
    failed = 0
    for filename in filenames:
        for host, (asset, address, account) in targets.items():
            try:
                with transaction.atomic():
                    log = FTPLog.objects.create(
                        org_id=execution.org_id, user=str(execution.creator)[:128],
                        remote_addr=execution.parameters.get('upload_remote_addr'),
                        asset=f'{asset}({address})'[:768], account=account[:128],
                        session=str(execution.id), operate=OperateChoices.upload,
                        filename=posixpath.join(destination, filename)[:1024],
                        is_success=(host, filename) in succeeded,
                    )
                    archive_upload(log, source_dir / filename, limit)
            except DatabaseError:
                failed += 1
                logger.exception('Upload audit write failed for execution %s, host %r, file %r',
                                 execution.id, host, filename)
    if failed:
        raise RuntimeError(f'Failed upload audit records: {failed}')
