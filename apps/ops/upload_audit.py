import logging
import posixpath
import uuid

from django.conf import settings
from django.core.files import File
from django.db import transaction

from audits.const import OperateChoices
from audits.models import FTPLog

logger = logging.getLogger(__name__)


def archive_upload(log, source, limit):
    if limit <= 0:
        return None
    try:
        with source.open('rb') as stream:
            file = File(stream, name=source.name)
            if file.size >= limit:
                return None
            log.archive_id = uuid.uuid4()
            _, error = log.save_file_to_storage(file)
            if error:
                raise error
            return log.archive_id
    except OSError:
        logger.exception('Unable to archive upload %s for execution %s', source.name, log.session)
        return None


def record_upload_results(execution, targets, source_dir, filenames, destination, succeeded):
    if not targets:
        return
    limit = settings.FTP_FILE_MAX_STORE * 1024 * 1024
    for filename in filenames:
        with transaction.atomic():
            logs = [
                FTPLog(
                    org_id=execution.org_id, user=str(execution.creator)[:128],
                    remote_addr=execution.parameters.get('upload_remote_addr'),
                    asset=f'{asset}({address})'[:768], account=account[:128],
                    session=str(execution.id), operate=OperateChoices.upload,
                    filename=posixpath.join(destination, filename)[:1024],
                    is_success=(host, filename) in succeeded,
                )
                for host, (asset, address, account) in targets.items()
            ]
            archive_id = archive_upload(logs[0], source_dir / filename, limit)
            for log in logs:
                log.archive_id = archive_id
                log.has_file = archive_id is not None
                log.save(force_insert=True)
