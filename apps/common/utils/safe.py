import logging
import subprocess
from collections.abc import Iterable
from os import PathLike

logger = logging.getLogger(__name__)


def safe_run_cmd(
        cmd_args: Iterable[object], shell: bool = False, quiet: bool = False,
) -> subprocess.CompletedProcess[bytes] | None:
    if shell:
        raise ValueError("shell=True is not allowed in safe_run_cmd. " "Pass command as a list with shell=False.")
    command = [str(arg) for arg in cmd_args]
    try:
        if quiet:
            return subprocess.run(command, shell=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return subprocess.run(command, shell=False)
    except Exception as e:
        logger.error("Failed to run command %s: %s", command, e)
        return None


def truncate_file(file_path: str | bytes | PathLike[str] | PathLike[bytes] | int) -> None:
    try:
        with open(file_path, "w"):
            pass
    except Exception as e:
        logger.error("Failed to truncate file %s: %s", file_path, e)


def find_and_delete_files(
        directory: str | PathLike[str], name_pattern: str | None = None, mtime_days: str | int | float | None = None,
) -> subprocess.CompletedProcess[bytes] | None:
    cmd = ["find", str(directory), "-type", "f"]
    if mtime_days is not None:
        cmd.extend(["-mtime", "+%s" % int(mtime_days)])
    if name_pattern is not None:
        cmd.extend(["-name", str(name_pattern)])
    cmd.append("-delete")
    return safe_run_cmd(cmd)


def find_and_delete_empty_dirs(directory: str | PathLike[str]) -> subprocess.CompletedProcess[bytes] | None:
    cmd = ["find", str(directory), "-type", "d", "-empty", "-delete"]
    return safe_run_cmd(cmd)
