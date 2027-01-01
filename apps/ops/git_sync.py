"""Git projects: files that come from a Git repository.

A sync fetches the configured branch, tag or commit into a cache repository
(`DATA_DIR/ops/projects/<id>/git/`), checks the commit's tree like an uploaded zip
(no symbolic links, bounded size and file count, a project entry), exports it to
the project draft and publishes it. Publishing content equal to the latest revision
creates no revision, so syncing an unchanged commit only records the sync time.

Git runs hardened: only https and ssh, no hooks, no redirects, no submodules, no
system or global configuration, a temporary HOME, and a timeout. Passwords reach git
through GIT_ASKPASS and SSH keys through a 0600 file, never through the URL or the
command line. The first SSH sync records the host key; later syncs fail when it
changes, until someone resets it.
"""
import base64
import hashlib
import ipaddress
import os
import re
import shlex
import shutil
import socket
import subprocess
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Iterator
from urllib.parse import urlsplit

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext

from common.utils import get_logger
from ops.const import GitRefType, GitSyncStatus, Types
from ops.models import Credential, CredentialKind, Project, ResourceRevision
from ops.project_manifest import ManifestError, read_manifest

if TYPE_CHECKING:
    from ops.models import JobExecution
    from users.models import User

logger = get_logger(__file__)

__all__ = [
    'GitError', 'GitRemote', 'SyncResult', 'parse_git_url', 'check_git_ref', 'check_git_host',
    'host_key_fingerprints', 'list_remote_refs', 'sync_project', 'sync_before_run', 'project_git_root',
    'remove_git_cache',
]

# Tests may sync file:// URLs of local bare repositories. Never set it elsewhere.
ALLOW_LOCAL_REPOSITORIES = False

MASK = '******'
SHA_RE = re.compile(r'^[0-9a-f]{40}$')
SCP_RE = re.compile(r'^(?P<user>[A-Za-z0-9._~+-]+)@(?P<host>[A-Za-z0-9.-]+|\[[0-9A-Fa-f:.]+\]):(?P<path>.+)$')
URL_USERINFO_RE = re.compile(r'((?:https?|ssh)://)[^/@\s]+@', re.IGNORECASE)
MAX_REFS = 200
LS_REMOTE_TIMEOUT = 30
ERROR_MAX_LENGTH = 2000
# Environment passed through to git: proxies and CA bundles of the deployment.
PASSED_ENV = (
    'http_proxy', 'https_proxy', 'no_proxy', 'all_proxy', 'HTTP_PROXY', 'HTTPS_PROXY', 'NO_PROXY', 'ALL_PROXY',
    'SSL_CERT_FILE', 'SSL_CERT_DIR', 'GIT_SSL_CAINFO',
)
HOST_KEY_CHANGED = ('REMOTE HOST IDENTIFICATION HAS CHANGED', 'Host key verification failed')


class GitError(Exception):
    """A sync or ls-remote failure; the message is masked and safe to show."""


class SyncAlreadyRunning(GitError):
    """Another worker is syncing the project; raised only when not waiting for it."""


@dataclass
class GitRemote:
    url: str
    scheme: str
    host: str
    port: int | None = None


@dataclass
class SyncResult:
    commit: str
    revision: ResourceRevision
    created: bool


# ---------------------------------------------------------------- validation


def _invalid_url() -> GitError:
    return GitError(gettext('Use an https://, ssh:// or user@host:path URL'))


def parse_git_url(url: str) -> GitRemote:
    """Check a repository URL: https://, ssh:// or scp-like user@host:path only."""
    url = (url or '').strip()
    if not url:
        raise GitError(gettext('Enter the URL of the repository'))
    if len(url) > 1024 or url.startswith('-') or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url):
        raise _invalid_url()
    lower = url.lower()
    if ALLOW_LOCAL_REPOSITORIES and lower.startswith('file://'):
        return GitRemote(url, 'file', '')
    if lower.startswith(('https://', 'ssh://')):
        parts = urlsplit(url)
        try:
            port = parts.port
        except ValueError:
            raise _invalid_url()
        host = parts.hostname or ''
        scheme = parts.scheme.lower()
        if parts.password is not None or (scheme == 'https' and parts.username):
            raise GitError(gettext('Put user names and passwords in a Git credential, not in the URL'))
        if not host or host.startswith('-') or not parts.path.strip('/'):
            raise _invalid_url()
        return GitRemote(url, scheme, host, port)
    match = SCP_RE.match(url)
    if match and '://' not in url:
        host = match['host'].strip('[]')
        if host.startswith('-') or match['path'].startswith('-'):
            raise _invalid_url()
        return GitRemote(url, 'ssh', host)
    raise _invalid_url()


def valid_ref_name(name: str) -> bool:
    """The rules of `git check-ref-format` for a branch or tag name."""
    if not name or len(name) > 255 or name == '@' or name.startswith(('-', '/')):
        return False
    if name.endswith(('/', '.', '.lock')) or '..' in name or '@{' in name or '//' in name:
        return False
    if any(ord(c) < 32 or ord(c) == 127 or c in ' ~^:?*[\\' for c in name):
        return False
    return all(not part.startswith('.') and not part.endswith('.lock') for part in name.split('/'))


def check_git_ref(ref_type: str, ref: str) -> str:
    """The normalized ref of a branch, tag or commit; raises GitError."""
    ref = (ref or '').strip()
    if ref_type == GitRefType.commit:
        ref = ref.lower()
        if not SHA_RE.match(ref):
            raise GitError(gettext('Enter the full 40-character commit SHA'))
        return ref
    if ref_type not in (GitRefType.branch, GitRefType.tag):
        raise GitError(gettext('Choose a branch, tag or commit'))
    if not ref:
        raise GitError(gettext('Enter a branch or tag'))
    if not valid_ref_name(ref):
        raise GitError(gettext('Invalid branch or tag name'))
    return ref


def allowed_hosts() -> list[str]:
    value: Any = getattr(settings, 'OPS_GIT_ALLOWED_HOSTS', None) or []
    if isinstance(value, str):
        value = value.split(',')
    return [str(h).strip().lower().rstrip('.') for h in value if str(h).strip()]


def _blocked_address(address: str) -> bool:
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(address.split('%')[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or (
        isinstance(ip, ipaddress.IPv4Address) and ip in ipaddress.IPv4Network('0.0.0.0/8')
    )


def check_git_host(remote: GitRemote) -> None:
    """Refuse hosts that resolve to loopback, link-local or unspecified addresses.

    Hosts in OPS_GIT_ALLOWED_HOSTS are always allowed; when it is set, other hosts are
    not. Private addresses (an internal GitLab) are allowed.
    """
    if remote.scheme == 'file':
        return
    host = remote.host.lower().rstrip('.')
    allowed = allowed_hosts()
    if allowed:
        if host not in allowed:
            raise GitError(gettext('The host {host} is not one of the allowed Git hosts').format(host=host))
        return
    try:
        infos = socket.getaddrinfo(host, remote.port or None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError, OSError):
        raise GitError(gettext('Cannot resolve the host {host}').format(host=host))
    for info in infos:
        if _blocked_address(str(info[4][0])):
            raise GitError(gettext(
                'The host {host} resolves to a local address; add it to OPS_GIT_ALLOWED_HOSTS to allow it'
            ).format(host=host))


def host_key_fingerprints(known_hosts: str) -> list[dict]:
    """The SHA256 fingerprints of known_hosts lines, as ssh-keygen -l shows them."""
    result = []
    for line in (known_hosts or '').splitlines():
        fields = line.split()
        if len(fields) < 3 or line.startswith('#'):
            continue
        try:
            blob = base64.b64decode(fields[2], validate=True)
        except ValueError:
            continue
        digest = base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip('=')
        result.append({'host': fields[0], 'type': fields[1], 'fingerprint': f'SHA256:{digest}'})
    return result


# ---------------------------------------------------------------- git runner


def _limit_bytes() -> int:
    return int(getattr(settings, 'OPS_GIT_MAX_SIZE_MB', 200)) * 1024 * 1024


def _limit_files() -> int:
    return int(getattr(settings, 'OPS_GIT_MAX_FILES', 10000))


def _timeout() -> int:
    return int(getattr(settings, 'OPS_GIT_SYNC_TIMEOUT', 300))


def _write_private(path: str, content: str, mode: int = 0o600) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    with os.fdopen(fd, 'w') as f:
        f.write(content)


class GitSession:
    """A temporary HOME with the askpass script, SSH key and known_hosts of one sync.

    Everything is removed when the session ends.
    """

    def __init__(self, credential: Credential | None = None, host_key: str = '', timeout: int | None = None):
        inputs = credential.inputs if credential is not None and isinstance(credential.inputs, dict) else {}
        self.username = str(inputs.get('username') or '')
        self.password = str(inputs.get('password') or '')
        self.ssh_key = str(inputs.get('ssh_key') or '')
        self.passphrase = str(inputs.get('ssh_key_passphrase') or '')
        self.host_key = host_key or ''
        self.timeout = timeout or _timeout()
        self.deadline = time.monotonic() + self.timeout
        self.tmp = ''
        self.env: dict[str, str] = {}
        self.known_hosts = ''

    @property
    def secrets(self) -> list[str]:
        values = [self.password, self.passphrase, self.ssh_key]
        values += [line.strip() for line in self.ssh_key.splitlines() if len(line.strip()) >= 8]
        return [v for v in values if v and len(v) >= 4]

    def mask(self, text: str) -> str:
        text = URL_USERINFO_RE.sub(r'\1' + MASK + '@', text or '')
        for value in sorted(self.secrets, key=len, reverse=True):
            text = text.replace(value, MASK)
        return text

    def __enter__(self) -> 'GitSession':
        self.tmp = tempfile.mkdtemp(prefix='jms-git-')
        try:
            self._prepare()
        except BaseException:
            shutil.rmtree(self.tmp, ignore_errors=True)
            raise
        return self

    def __exit__(self, *exc: Any) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _prepare(self) -> None:
        home = os.path.join(self.tmp, 'home')
        os.mkdir(home, 0o700)
        for name, value in (('username', self.username), ('password', self.password),
                            ('passphrase', self.passphrase)):
            _write_private(os.path.join(self.tmp, name), value)
        askpass = os.path.join(self.tmp, 'askpass.sh')
        q = shlex.quote
        _write_private(askpass, '\n'.join([
            '#!/bin/sh',
            'case "$1" in',
            f'  Username*|username*) cat {q(os.path.join(self.tmp, "username"))} ;;',
            f'  *assphrase*) cat {q(os.path.join(self.tmp, "passphrase"))} ;;',
            f'  *) cat {q(os.path.join(self.tmp, "password"))} ;;',
            'esac', '',
        ]), mode=0o700)
        self.known_hosts = os.path.join(self.tmp, 'known_hosts')
        _write_private(self.known_hosts, self.host_key.strip() + '\n' if self.host_key.strip() else '')
        ssh = [
            'ssh', '-F', '/dev/null', '-o', 'IdentitiesOnly=yes', '-o', f'UserKnownHostsFile={self.known_hosts}',
            '-o', 'GlobalKnownHostsFile=/dev/null', '-o', 'StrictHostKeyChecking=accept-new',
            '-o', 'UpdateHostKeys=no', '-o', 'HashKnownHosts=no', '-o', 'PasswordAuthentication=no',
            '-o', 'KbdInteractiveAuthentication=no', '-o', 'ConnectTimeout=30',
        ]
        if self.ssh_key:
            key = os.path.join(self.tmp, 'id_key')
            _write_private(key, self.ssh_key.strip() + '\n')
            ssh += ['-i', key]
        env = {name: os.environ[name] for name in PASSED_ENV if os.environ.get(name)}
        env.update({
            'PATH': os.environ.get('PATH') or '/usr/local/bin:/usr/bin:/bin',
            'HOME': home, 'LANG': 'C', 'LC_ALL': 'C',
            'GIT_TERMINAL_PROMPT': '0', 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
            'GIT_ASKPASS': askpass, 'SSH_ASKPASS': askpass, 'SSH_ASKPASS_REQUIRE': 'force',
            'GIT_SSH_COMMAND': ' '.join(q(part) for part in ssh), 'GIT_SSH_VARIANT': 'ssh',
            'GIT_PROTOCOL_FROM_USER': '0', 'GIT_LFS_SKIP_SMUDGE': '1',
        })
        self.env = env

    def git_args(self) -> list[str]:
        args = [
            'git', '-c', 'protocol.allow=never', '-c', 'protocol.https.allow=always',
            '-c', 'protocol.ssh.allow=always', '-c', 'core.hooksPath=/dev/null', '-c', 'core.symlinks=false',
            '-c', 'http.followRedirects=false', '-c', 'submodule.recurse=false', '-c', 'credential.helper=',
            '-c', 'core.fsmonitor=false',
        ]
        if ALLOW_LOCAL_REPOSITORIES:
            args += ['-c', 'protocol.file.allow=always']
        return args

    def run(self, args: list[str], env: dict[str, str] | None = None) -> str:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise GitError(gettext('Git timed out after {seconds} seconds').format(seconds=self.timeout))
        try:
            proc = subprocess.run(
                self.git_args() + args, env={**self.env, **(env or {})}, stdin=subprocess.DEVNULL,
                capture_output=True, timeout=remaining, check=False,
            )
        except subprocess.TimeoutExpired:
            raise GitError(gettext('Git timed out after {seconds} seconds').format(seconds=self.timeout))
        except OSError as e:
            raise GitError(gettext('Cannot run git: {error}').format(error=e))
        if proc.returncode != 0:
            message = proc.stderr.decode('utf-8', 'replace').strip() or proc.stdout.decode('utf-8', 'replace').strip()
            if any(marker in message for marker in HOST_KEY_CHANGED) and self.host_key.strip():
                raise GitError(gettext(
                    'The SSH host key of the server changed. Check the server; if the change is expected, '
                    'reset the host key of the project and sync again'
                ))
            message = self.mask(message)[-ERROR_MAX_LENGTH:]
            raise GitError(message or gettext('Git exited with status {code}').format(code=proc.returncode))
        return proc.stdout.decode('utf-8', 'replace')

    def recorded_host_key(self) -> str:
        try:
            with open(self.known_hosts) as f:
                return f.read().strip()
        except OSError:
            return ''


def list_remote_refs(url: str, credential: Credential | None = None) -> dict:
    """Branches and tags of a repository (at most MAX_REFS each), for forms."""
    remote = parse_git_url(url)
    check_git_host(remote)
    with GitSession(credential, timeout=min(_timeout(), LS_REMOTE_TIMEOUT)) as session:
        output = session.run(['ls-remote', '--heads', '--tags', '--', remote.url])
    branches, tags = set(), set()
    for line in output.splitlines():
        _sha, _sep, name = line.partition('\t')
        if name.startswith('refs/heads/'):
            branches.add(name[len('refs/heads/'):])
        elif name.startswith('refs/tags/'):
            tags.add(name[len('refs/tags/'):].removesuffix('^{}'))
    return {
        'branches': sorted(branches)[:MAX_REFS], 'tags': sorted(tags)[:MAX_REFS],
        'truncated': len(branches) > MAX_REFS or len(tags) > MAX_REFS,
    }


# ---------------------------------------------------------------- sync


def project_git_root(project_id: Any) -> str:
    return os.path.join(settings.DATA_DIR, 'ops', 'projects', str(project_id))


def remove_git_cache(project_id: Any) -> None:
    shutil.rmtree(os.path.join(project_git_root(project_id), 'git'), ignore_errors=True)


def _dir_size(path: str) -> int:
    total = 0
    for root, _dirs, names in os.walk(path):
        for name in names:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def _fetch(session: GitSession, repo: str, remote: GitRemote, ref_type: str, ref: str) -> str:
    """Fetch the ref into the cache repository; returns the commit SHA."""
    if not os.path.isdir(os.path.join(repo, 'objects')):
        shutil.rmtree(repo, ignore_errors=True)
        os.makedirs(repo, mode=0o750)
        session.run(['init', '--bare', '-q', repo])
    git_dir = f'--git-dir={repo}'
    fetch = [git_dir, 'fetch', '--no-tags', '--no-recurse-submodules', '--quiet']
    refspecs: dict[str, str] = {GitRefType.branch: f'refs/heads/{ref}', GitRefType.tag: f'refs/tags/{ref}'}
    refspec = refspecs.get(ref_type, ref)
    try:
        session.run(fetch + ['--depth', '1', '--', remote.url, refspec])
    except GitError:
        if ref_type != GitRefType.commit:
            raise
        # Servers that refuse to send a commit by SHA: fetch everything and look for it.
        full = fetch + (['--unshallow'] if os.path.exists(os.path.join(repo, 'shallow')) else [])
        session.run(full + ['--', remote.url, '+refs/heads/*:refs/jms/heads/*', '+refs/tags/*:refs/jms/tags/*'])
        try:
            session.run([git_dir, 'cat-file', '-e', f'{ref}^{{commit}}'])
        except GitError:
            raise GitError(gettext('Commit {commit} is not in the repository').format(commit=ref))
        return ref
    return session.run([git_dir, 'rev-parse', '--verify', '-q', 'FETCH_HEAD^{commit}']).strip()


def _check_tree(session: GitSession, repo: str, commit: str) -> list[str]:
    """Check the tree of `commit` like an uploaded zip; returns skipped submodules."""
    output = session.run([f'--git-dir={repo}', 'ls-tree', '-r', '-l', '-z', '--full-tree', commit])
    files, total, submodules = 0, 0, []
    max_files, max_bytes = _limit_files(), _limit_bytes()
    for entry in output.split('\0'):
        if not entry:
            continue
        meta, _sep, path = entry.partition('\t')
        mode, kind, _sha, size = (meta.split() + ['', '', '', ''])[:4]
        parts = path.split('/')
        if any(p in ('', '.', '..') or p.lower() == '.git' for p in parts):
            raise GitError(gettext('Invalid file path in the repository: {path}').format(path=path))
        if kind == 'commit':
            submodules.append(path)
            continue
        if mode == '120000':
            raise GitError(gettext('Projects with symbolic links cannot be synced: {path}').format(path=path))
        files += 1
        total += int(size) if size.isdigit() else 0
        if files > max_files:
            raise GitError(gettext('The repository has more than {count} files').format(count=max_files))
        if total > max_bytes:
            raise GitError(gettext('The repository is larger than {size} MB').format(size=max_bytes // 1024 // 1024))
    return submodules


def _export(session: GitSession, repo: str, commit: str, dest: str) -> None:
    """Write the files of `commit` to the new directory `dest`."""
    os.makedirs(dest, mode=0o750)
    index = os.path.join(session.tmp, 'index')
    env = {'GIT_INDEX_FILE': index}
    session.run([f'--git-dir={repo}', 'read-tree', commit], env=env)
    session.run([f'--git-dir={repo}', f'--work-tree={dest}', 'checkout-index', '-a', '-f'], env=env)
    for root, dirs, names in os.walk(dest):
        for name in dirs + names:
            if os.path.islink(os.path.join(root, name)):
                raise GitError(gettext('Projects with symbolic links cannot be synced: {path}').format(
                    path=os.path.relpath(os.path.join(root, name), dest)))


@contextmanager
def _replace_draft(src: str | None, draft: str) -> Iterator[None]:
    if src is None:
        yield
        return
    old = f'{draft}.old-{uuid.uuid4().hex[:8]}'
    if os.path.lexists(draft):
        os.rename(draft, old)
    try:
        os.rename(src, draft)
        yield
    except BaseException:
        shutil.rmtree(draft, ignore_errors=True)
        if os.path.lexists(old):
            os.rename(old, draft)
        raise
    shutil.rmtree(old, ignore_errors=True)


@contextmanager
def _sync_lock(project_id: Any, wait: bool = True) -> Iterator[None]:
    """One sync of a project at a time, across workers. Runs wait for a running sync;
    manual syncs give up at once, so repeated clicks cannot hold every celery worker."""
    from common.utils.lock import DistributedLock
    lock = DistributedLock(f'ops.project_git_sync.{project_id}', expire=_timeout() + 120)
    if not wait:
        if not lock.acquire(blocking=False):
            raise SyncAlreadyRunning(gettext('Another sync of this project is still running'))
    elif not lock.acquire(blocking=True, timeout=_timeout()):
        raise GitError(gettext('Another sync of this project is still running'))
    try:
        yield
    finally:
        try:
            lock.release()
        except Exception:  # Expired meanwhile.
            pass


def _sync_changelog(session: GitSession, repo: str, commit: str) -> str:
    try:
        subject = session.run([f'--git-dir={repo}', 'show', '-s', '--format=%s', commit]).strip()
    except GitError:
        subject = ''
    return f'{commit[:7]} {subject}'.strip()[:1024]


def sync_project(project: Project, user: 'User | None' = None, log: Any = print, wait: bool = True, *,
                 detect_kind: bool = False) -> SyncResult:
    """Sync a Git project and publish a new commit. Raises GitError (also recorded on
    the project as `sync_error`), or SyncAlreadyRunning without waiting when `wait` is
    false and another sync holds the project."""
    from ops.revisions import RevisionError, publish

    if not project.is_git:
        raise GitError(gettext('Only Git projects can be synced'))
    with _sync_lock(project.pk, wait=wait):
        project.refresh_from_db()
        Project.objects.filter(pk=project.pk).update(sync_status=GitSyncStatus.running)
        try:
            result = _sync_locked(project, user, log, publish, detect_kind)
        except RevisionError as e:
            error = GitError(' '.join(str(v) for v in _flatten(e.detail)))
            _record_failure(project, error)
            raise error
        except ManifestError as exc:
            error = GitError(str(exc))
            _record_failure(project, error)
            raise error from exc
        except GitError as e:
            _record_failure(project, e)
            raise
        except Exception as e:
            logger.exception('Sync of Git project %s failed', project.pk)
            error = GitError(gettext('The sync failed: {error}').format(error=type(e).__name__))
            _record_failure(project, error)
            raise error
    return result


def _flatten(detail: Any) -> list:
    if isinstance(detail, dict):
        return [item for value in detail.values() for item in _flatten(value)]
    if isinstance(detail, (list, tuple)):
        return [item for value in detail for item in _flatten(value)]
    return [detail]


def _record_failure(project: Project, error: GitError) -> None:
    Project.objects.filter(pk=project.pk).update(
        sync_status=GitSyncStatus.failed, sync_error=str(error)[:ERROR_MAX_LENGTH], last_synced_at=timezone.now(),
    )


def _sync_locked(project: Project, user: 'User | None', log: Any, publish: Any, detect_kind: bool) -> SyncResult:
    remote = parse_git_url(project.git_url)
    ref = check_git_ref(project.git_ref_type, project.git_ref)
    check_git_host(remote)
    root = project_git_root(project.pk)
    os.makedirs(root, mode=0o750, exist_ok=True)
    repo = os.path.join(root, 'git')
    credential = project.git_credential
    if credential is not None and credential.kind != CredentialKind.git:
        raise GitError(gettext('The credential of a Git project must be a Git credential'))
    with GitSession(credential, host_key=project.git_host_key) as session:
        log(gettext('Fetching {ref} from {url}').format(ref=ref, url=session.mask(remote.url)))
        commit = _fetch(session, repo, remote, project.git_ref_type, ref)
        if _dir_size(repo) > 2 * _limit_bytes() + 64 * 1024 * 1024:
            remove_git_cache(project.pk)
            raise GitError(gettext('The repository is larger than {size} MB').format(size=_limit_bytes() // 1024 // 1024))
        host_key = session.recorded_host_key() if remote.scheme == 'ssh' else ''
        if host_key and host_key != project.git_host_key.strip():
            Project.objects.filter(pk=project.pk).update(git_host_key=host_key)
            project.git_host_key = host_key
            log(gettext('Recorded the SSH host key: {keys}').format(
                keys=', '.join(f"{k['type']} {k['fingerprint']}" for k in host_key_fingerprints(host_key))))
        log(gettext('Commit {commit}').format(commit=commit))
        draft = project.draft_dir
        latest = project.latest_revision
        unchanged = (
            latest is not None and latest.commit == commit and commit == project.git_commit and os.path.isdir(draft)
        )
        tmp = None if unchanged else f'{draft}.sync-{uuid.uuid4().hex[:8]}'
        try:
            if tmp:
                submodules = _check_tree(session, repo, commit)
                if submodules:
                    log(gettext('Submodules are not synced: {paths}').format(paths=', '.join(submodules[:20])))
                _export(session, repo, commit, tmp)
            root_dir = tmp or draft
            manifest = read_manifest(root_dir)
            kind, entry = project.kind, project.default_entry
            if manifest:
                if latest and manifest.kind != kind:
                    raise GitError(gettext('The project type cannot change'))
                kind, entry = manifest.kind, manifest.entry
            else:
                from ops.playbook_entry import project_entries
                if project.manifest:
                    entry = ''
                _, entries = project_entries(root_dir, kind, entry)
                if detect_kind and not latest and not entry and not entries and kind == 'playbook':
                    _, scripts = project_entries(root_dir, 'script')
                    if scripts:
                        kind, entries = 'script', scripts
                if entry and not any(item['is_default'] for item in entries):
                    raise GitError(gettext('Entry file not found: {}').format(entry))
                if not entries and kind == 'script':
                    raise GitError(gettext('The repository has no script entry'))
                if not entries:
                    raise GitError(gettext('The repository has no playbook entry at its top level'))
            changelog = _sync_changelog(session, repo, commit)
            with _replace_draft(tmp, draft), transaction.atomic():
                Project.objects.filter(pk=project.pk).update(git_commit=commit, kind=kind, default_entry=entry)
                if tmp:
                    for line in project.check_dangerous_keywords():
                        log(gettext("Line {line} of {file} contains the dangerous keyword '{keyword}'").format(**line))
                revision, created = publish(project, user, changelog, manifest=manifest)
            project.git_commit, project.kind, project.default_entry = commit, kind, entry
        finally:
            if tmp:
                shutil.rmtree(tmp, ignore_errors=True)
    Project.objects.filter(pk=project.pk).update(
        sync_status=GitSyncStatus.success, sync_error='', last_synced_at=timezone.now(),
    )
    if created:
        log(gettext('Published revision {version}').format(version=revision.version))
    else:
        log(gettext('No new commit; revision {version} is current').format(version=revision.version))
    return SyncResult(commit=commit, revision=revision, created=created)


# ---------------------------------------------------------------- runs


def sync_before_run(execution: 'JobExecution') -> None:
    """Sync the Git project of a project run that follows the latest project revision,
    when the project syncs before runs. Retries and pinned revisions do not sync."""
    if execution.job_type not in (Types.playbook, Types.adhoc) or getattr(execution, 'retry_of_id', None):
        return
    if execution.confirmed_targets is not None:
        return  # Already synced before confirmation. Never replace a reviewed revision.
    job = execution.job_template
    if job is None:
        return
    from ops.revisions import run_content
    content = run_content(execution.revisions, 'template')
    if content is not None:
        project_id, pinned = content.get('project'), content.get('project_revision')
    elif execution.is_draft_run:
        project_id, pinned = job.project_id, job.project_revision
    else:
        return
    if not project_id or pinned:
        return
    project = Project.objects.filter(pk=project_id).first()
    if project is None or not project.is_git or not project.sync_before_run:
        return
    print(gettext('Syncing Git project {name} before the run').format(name=project.name))
    try:
        result = sync_project(project, execution.creator)
    except GitError as e:
        raise GitError(gettext('Syncing the Git project failed: {error}').format(error=e))
    revision = result.revision
    if execution.project_revision_id and revision.pk != execution.project_revision_id:
        execution.project_revision = revision
        execution._current_job_cache = None
        if 'inventory' in vars(execution):
            del execution.inventory
        if execution.job_type == Types.adhoc:
            execution.material = execution.current_job.material
        execution.save(update_fields=['project_revision', 'material'])
        print(gettext('The run uses revision {version} ({commit})').format(
            version=revision.version, commit=result.commit[:7]))
