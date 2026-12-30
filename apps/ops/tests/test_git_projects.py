import json
import os
import socket
import stat
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from assets.models import PlatformAutomation
from workspaces.const import WorkspaceAssetAction
from workspaces.models import WorkspaceAssetGrant
from ops import git_sync
from ops.const import GitSyncStatus, ProjectSourceType, Types
from ops.git_sync import (
    GitError, GitRemote, GitSession, check_git_host, check_git_ref, host_key_fingerprints, parse_git_url,
    sync_before_run, sync_project,
)
from ops.models import Credential, JobExecution, Project, Variable
from ops.revisions import has_unpublished_changes, publish
from ops.tests.test_workspace_scope import JOB_PERMS, WorkspaceScopeTestCase

PROJECT_PERMS = ('ops.view_project', 'ops.add_project', 'ops.change_project', 'ops.delete_project')
PROJECTS = '/api/v1/ops/projects/'
GIT_ENV = {
    'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': tempfile.gettempdir(),
    'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
    'GIT_AUTHOR_NAME': 'test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
    'GIT_COMMITTER_NAME': 'test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
}
PLAY = '- hosts: all\n  tasks: []\n'


def git(*args: str, cwd: str | None = None) -> str:
    return subprocess.run(['git', *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True).stdout


class LocalRepo:
    """A bare repository and a work tree that pushes to it."""

    def __init__(self, root: str):
        self.bare = os.path.join(root, 'origin.git')
        self.work = os.path.join(root, 'work')
        git('init', '-q', '--bare', '-b', 'main', self.bare)
        git('init', '-q', '-b', 'main', self.work)
        git('remote', 'add', 'origin', self.bare, cwd=self.work)

    @property
    def url(self) -> str:
        return f'file://{self.bare}'

    def commit(self, files: dict[str, str | None], message: str = 'change', symlinks: dict | None = None) -> str:
        for name, text in files.items():
            path = Path(self.work, name)
            if text is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        for name, target in (symlinks or {}).items():
            os.symlink(target, os.path.join(self.work, name))
        git('add', '-A', cwd=self.work)
        git('commit', '-q', '-m', message, cwd=self.work)
        git('push', '-q', 'origin', 'HEAD:main', cwd=self.work)
        return git('rev-parse', 'HEAD', cwd=self.work).strip()


class GitValidationTests(SimpleTestCase):
    def test_only_https_ssh_and_scp_urls_are_accepted(self) -> None:
        for url in ('https://git.example.com/ops/play.git', 'ssh://git@git.example.com:2222/ops/play.git',
                    'git@git.example.com:ops/play.git'):
            self.assertEqual(parse_git_url(url).url, url)
        for url in ('file:///tmp/repo', '/tmp/repo', 'ext::sh -c touch% /tmp/x', '-uhttps://x/y', 'http://x/y',
                    'git@host:-oProxyCommand=x', 'ssh://-oProxyCommand=x/y', 'https://x/y z', ''):
            with self.assertRaises(GitError, msg=url):
                parse_git_url(url)

    def test_passwords_in_urls_are_refused(self) -> None:
        for url in ('https://user:pass@git.example.com/a.git', 'https://user@git.example.com/a.git',
                    'ssh://git:pass@git.example.com/a.git'):
            with self.assertRaisesMessage(GitError, 'credential'):
                parse_git_url(url)

    def test_refs_follow_check_ref_format(self) -> None:
        self.assertEqual(check_git_ref('branch', ' release/1.0 '), 'release/1.0')
        self.assertEqual(check_git_ref('commit', 'A' * 40), 'a' * 40)
        for ref_type, ref in (('branch', '-x'), ('branch', 'a..b'), ('tag', 'x.lock'), ('branch', 'a b'),
                              ('branch', '.hidden'), ('branch', ''), ('commit', 'abc123'), ('other', 'main')):
            with self.assertRaises(GitError, msg=ref):
                check_git_ref(ref_type, ref)

    def test_local_addresses_are_refused_unless_allowed(self) -> None:
        def resolve(address):
            return lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 443))]

        for address in ('127.0.0.1', '169.254.169.254', '0.0.0.0', '::1', '::ffff:127.0.0.1', 'fe80::1'):
            with patch('socket.getaddrinfo', resolve(address)), self.assertRaises(GitError, msg=address):
                check_git_host(GitRemote('https://git.internal/a.git', 'https', 'git.internal'))
        with patch('socket.getaddrinfo', resolve('10.1.2.3')):
            check_git_host(GitRemote('https://git.internal/a.git', 'https', 'git.internal'))
        with patch('socket.getaddrinfo', resolve('127.0.0.1')), override_settings(OPS_GIT_ALLOWED_HOSTS=['git.internal']):
            check_git_host(GitRemote('https://git.internal/a.git', 'https', 'git.internal'))
            with self.assertRaisesMessage(GitError, 'allowed'):
                check_git_host(GitRemote('https://github.com/a.git', 'https', 'github.com'))
        with override_settings(OPS_GIT_ALLOWED_HOSTS='a.example.com, git.internal'):
            check_git_host(GitRemote('https://git.internal/a.git', 'https', 'git.internal'))

    def test_host_key_fingerprints(self) -> None:
        line = 'host ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl'
        [item] = host_key_fingerprints(line + '\n# comment\nbroken\n')
        self.assertEqual((item['host'], item['type']), ('host', 'ssh-ed25519'))
        self.assertTrue(item['fingerprint'].startswith('SHA256:'))


class GitSessionTests(SimpleTestCase):
    def test_secrets_reach_git_through_files_only(self) -> None:
        credential = Credential(kind='git', inputs={
            'username': 'deployer', 'password': 'pa55-word-x', 'ssh_key': 'KEY-LINE-ONE\nKEY-LINE-TWO\n',
            'ssh_key_passphrase': 'phrase-123',
        })
        with GitSession(credential) as session:
            tmp = session.tmp
            env = session.env
            self.assertNotIn('pa55-word-x', str(env) + ' '.join(session.git_args()))
            askpass = env['GIT_ASKPASS']
            self.assertEqual(stat.S_IMODE(os.stat(askpass).st_mode), 0o700)
            run = lambda prompt: subprocess.run([askpass, prompt], capture_output=True, text=True).stdout
            self.assertEqual(run("Username for 'https://x': "), 'deployer')
            self.assertEqual(run("Password for 'https://deployer@x': "), 'pa55-word-x')
            self.assertEqual(run('Enter passphrase for key /x: '), 'phrase-123')
            key = os.path.join(tmp, 'id_key')
            self.assertEqual(stat.S_IMODE(os.stat(key).st_mode), 0o600)
            self.assertIn(f'-i {key}', env['GIT_SSH_COMMAND'])
            self.assertIn('StrictHostKeyChecking=accept-new', env['GIT_SSH_COMMAND'])
            self.assertEqual(env['GIT_CONFIG_GLOBAL'], '/dev/null')
            self.assertEqual(session.mask('fatal: pa55-word-x https://deployer:x@host/a KEY-LINE-TWO'),
                             'fatal: ****** https://******@host/a ******')
        self.assertFalse(os.path.exists(tmp))

    def test_git_runs_with_hardened_options_and_masks_errors(self) -> None:
        credential = Credential(kind='git', inputs={'username': 'u', 'password': 'pa55-word-x'})
        with GitSession(credential) as session, patch('subprocess.run') as run:
            run.return_value = subprocess.CompletedProcess([], 128, b'', b'fatal: auth failed for pa55-word-x')
            with self.assertRaisesMessage(GitError, 'fatal: auth failed for ******'):
                session.run(['ls-remote', '--', 'https://h/a.git'])
            args = run.call_args.args[0]
            for option in ('protocol.allow=never', 'core.hooksPath=/dev/null', 'http.followRedirects=false',
                           'core.symlinks=false'):
                self.assertIn(option, args)
            self.assertNotIn('protocol.file.allow=always', args)
            run.side_effect = subprocess.TimeoutExpired(args, 1)
            with self.assertRaisesMessage(GitError, 'timed out'):
                session.run(['fetch'])


class GitProjectTestCase(WorkspaceScopeTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.data_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(DATA_DIR=self.data_dir, SECURITY_COMMAND_EXECUTION=True))
        self.enterContext(patch.object(git_sync, 'ALLOW_LOCAL_REPOSITORIES', True))
        self.enterContext(patch('ops.api.job.run_ops_job_execution'))
        self.repo = LocalRepo(self.enterContext(tempfile.TemporaryDirectory()))
        self.first = self.repo.commit({'main.yml': PLAY, 'roles/web/tasks/main.yml': 'one\n'}, 'first')
        self.project = Project.objects.create(
            name='git-deploy', creator=self.alice, workspace=self.team, source_type=ProjectSourceType.git,
            git_url=self.repo.url, git_ref_type='branch', git_ref='main',
        )

    def sync(self, project: Project | None = None):
        return sync_project(project or self.project, self.alice, log=lambda *args: None)


class GitSyncTests(GitProjectTestCase):
    def test_script_repository_tracks_entries_and_syncs_before_run(self) -> None:
        self.project.kind = 'script'
        self.project.sync_before_run = True
        self.project.save()
        self.repo.commit({'main.yml': None, 'tools/run.py': 'print(1)'})
        self.sync()
        job = self.make_job(self.bob, self.team, project=self.project, args='', module=None)
        execution = job.create_execution(self.bob)
        self.assertEqual(execution.current_job.args, 'print(1)')
        self.repo.commit({'tools/run.py': 'print(2)'})
        sync_before_run(execution)
        execution.refresh_from_db()
        self.assertEqual(execution.current_job.args, 'print(2)')
        self.assertEqual(execution.material, 'python:print(2)')
        self.project.default_entry = 'tools/run.py'
        self.project.save(update_fields=['default_entry'])
        self.repo.commit({'tools/run.py': None, 'other.sh': 'echo other'})
        with self.assertRaises(GitError):
            self.sync()
        self.assertEqual(Path(self.project.work_dir, 'tools/run.py').read_text(), 'print(2)')


    def test_new_commits_are_published_and_unchanged_ones_are_not(self) -> None:
        result = self.sync()
        self.assertEqual((result.commit, result.created, result.revision.version), (self.first, True, 1))
        self.project.refresh_from_db()
        self.assertEqual((self.project.git_commit, self.project.sync_status), (self.first, GitSyncStatus.success))
        self.assertIsNotNone(self.project.last_synced_at)
        revision = self.project.latest_revision
        self.assertEqual(revision.content['git'], {
            'url': self.repo.url, 'ref_type': 'branch', 'ref': 'main', 'commit': self.first,
        })
        self.assertEqual(revision.commit, self.first)
        self.assertTrue(revision.changelog.startswith(self.first[:7]))
        self.assertEqual(Path(revision.snapshot_dir, 'roles/web/tasks/main.yml').read_text(), 'one\n')
        self.assertFalse(has_unpublished_changes(self.project))

        result = self.sync()
        self.assertEqual((result.created, result.revision.version), (False, 1))

        second = self.repo.commit({'roles/web/tasks/main.yml': 'two\n', 'site.yml': PLAY}, 'second')
        result = self.sync()
        self.assertEqual((result.commit, result.created, result.revision.version), (second, True, 2))
        self.use(self.bob, self.team, PROJECT_PERMS)
        response = self.client.get(f'{PROJECTS}{self.project.id}/diff/?from=1&to=2')
        self.assertEqual(response.status_code, 200, response.data)
        files = {f['path']: f for f in response.data['files']}
        self.assertEqual({p: f['status'] for p, f in files.items()},
                         {'roles/web/tasks/main.yml': 'modified', 'site.yml': 'added'})
        self.assertIn('+two', files['roles/web/tasks/main.yml']['diff'])
        self.assertIn('git', [f['field'] for f in response.data['fields']])
        response = self.client.get(f'{PROJECTS}{self.project.id}/revisions/')
        self.assertEqual([(r['version'], r['commit']) for r in response.data], [(2, second), (1, self.first)])

    def test_tags_and_commits(self) -> None:
        git('tag', '-a', 'v1', '-m', 'v1', cwd=self.repo.work)
        git('push', '-q', 'origin', 'v1', cwd=self.repo.work)
        self.repo.commit({'later.yml': PLAY})
        Project.objects.filter(pk=self.project.pk).update(git_ref_type='tag', git_ref='v1')
        self.assertEqual(self.sync().commit, self.first)
        Project.objects.filter(pk=self.project.pk).update(git_ref_type='commit', git_ref=self.first)
        result = self.sync()
        # Same commit, another ref: the revision records the ref it came from.
        self.assertEqual((result.commit, result.revision.content['git']['ref_type']), (self.first, 'commit'))
        Project.objects.filter(pk=self.project.pk).update(git_ref='f' * 40)
        with self.assertRaises(GitError):
            self.sync()

    def test_rejected_trees_keep_the_last_good_sync(self) -> None:
        self.sync()
        self.repo.commit({}, 'link', symlinks={'passwd': '/etc/passwd'})
        with self.assertRaisesMessage(GitError, 'symbolic links'):
            self.sync()
        self.project.refresh_from_db()
        self.assertEqual(self.project.sync_status, GitSyncStatus.failed)
        self.assertIn('symbolic links', self.project.sync_error)
        self.assertEqual((self.project.git_commit, self.project.latest_revision.version), (self.first, 1))
        self.assertTrue(os.path.isfile(os.path.join(self.project.draft_dir, 'main.yml')))

        os.unlink(os.path.join(self.repo.work, 'passwd'))
        self.repo.commit({'main.yml': None, 'roles/web/tasks/main.yml': 'x\n'}, 'no entry')
        with self.assertRaisesMessage(GitError, 'playbook entry'):
            self.sync()
        self.repo.commit({'main.yml': PLAY, 'a.yml': PLAY, 'b.yml': PLAY})
        with override_settings(OPS_GIT_MAX_FILES=2), self.assertRaisesMessage(GitError, 'more than 2 files'):
            self.sync()
        with override_settings(OPS_GIT_MAX_SIZE_MB=0), self.assertRaisesMessage(GitError, 'larger than'):
            self.sync()
        self.assertEqual(self.sync().revision.version, 2)

    def test_manual_syncs_skip_a_running_sync_and_runs_wait(self) -> None:
        from common.utils.lock import DistributedLock
        from ops.tasks import sync_project_task
        self.sync()
        lock = DistributedLock(f'ops.project_git_sync.{self.project.pk}', expire=60)
        self.assertTrue(lock.acquire(blocking=False))
        try:
            with patch('builtins.print'):
                self.assertEqual(sync_project_task(str(self.project.pk), str(self.alice.pk)),
                                 {'ok': True, 'skipped': True})
            self.project.refresh_from_db()
            self.assertEqual(self.project.sync_status, GitSyncStatus.success)
            with override_settings(OPS_GIT_SYNC_TIMEOUT=1), self.assertRaisesMessage(GitError, 'still running'):
                self.sync()
        finally:
            lock.release()
        self.assertEqual(self.sync().revision.version, 1)

    def test_builtin_projects_are_unchanged(self) -> None:
        builtin = Project.objects.create(name='plain', creator=self.alice, workspace=self.team)
        os.makedirs(builtin.draft_dir)
        Path(builtin.draft_dir, 'main.yml').write_text(PLAY)
        revision, _created = publish(builtin, self.alice)
        self.assertNotIn('git', revision.content)
        self.assertIsNone(revision.commit)
        with self.assertRaises(GitError):
            self.sync(builtin)

    def test_unreachable_repositories_fail_the_sync(self) -> None:
        Project.objects.filter(pk=self.project.pk).update(git_url='https://127.0.0.1/a.git')
        with self.assertRaisesMessage(GitError, 'local address'):
            self.sync()
        self.project.refresh_from_db()
        self.assertEqual(self.project.sync_status, GitSyncStatus.failed)


class GitProjectAPITests(GitProjectTestCase):
    def test_create_queues_the_first_sync(self) -> None:
        self.use(self.bob, self.team, PROJECT_PERMS)
        with patch('ops.tasks.sync_project_task.apply_async') as task, self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(PROJECTS, {
                'name': 'from-git', 'source_type': 'git', 'git_url': self.repo.url, 'git_ref': 'main',
                'sync_before_run': True,
            }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['latest_revision'], None)
        self.assertEqual(response.data['sync_status']['value'], 'never')
        self.assertEqual(task.call_args.args[0][0], response.data['id'])

        for data, field in (
            ({'git_url': 'https://u:p@h/a.git', 'git_ref': 'main'}, 'git_url'),
            ({'git_url': self.repo.url, 'git_ref': '-x'}, 'git_ref'),
            ({'git_url': self.repo.url, 'git_ref': 'main', 'git_credential': str(self.other_credential().id)},
             'git_credential'),
        ):
            response = self.client.post(PROJECTS, {'name': 'bad', 'source_type': 'git', **data}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn(field, response.data)
        response = self.client.post(PROJECTS, {'name': 'plain', 'git_url': self.repo.url},
                                    format='json')
        self.assertEqual(response.status_code, 400, response.data)
        response = self.client.patch(f"{PROJECTS}{self.project.id}/", {'source_type': 'builtin'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)

    def other_credential(self) -> Credential:
        from workspaces.models import Workspace
        other = Workspace.objects.create(name='other', type='team', org_id=self.org.id)
        return Credential.objects.create(name='c', kind='git', inputs={'password': 'x' * 8}, workspace=other)

    def test_git_projects_are_read_only(self) -> None:
        self.sync()
        self.use(self.bob, self.team, PROJECT_PERMS)
        base = f'{PROJECTS}{self.project.id}/'
        file_url = f'/api/v1/ops/project/{self.project.id}/file/'
        self.assertEqual(self.client.get(file_url, {'key': 'main.yml'}).status_code, 200)
        self.assertEqual(self.client.patch(file_url, {'key': 'main.yml', 'content': 'x'}, format='json').status_code, 400)
        self.assertEqual(self.client.post(file_url, {'key': 'root', 'name': 'a.yml'}, format='json').status_code, 400)
        self.assertEqual(self.client.delete(f'{file_url}?key=main.yml').status_code, 400)
        self.assertEqual(self.client.post(f'{base}publish/', {}, format='json').status_code, 400)
        self.assertEqual(self.client.post(f'{base}revert-draft/', {}, format='json').status_code, 400)
        response = self.client.get(base)
        self.assertFalse(response.data['has_unpublished_changes'])
        self.assertEqual(response.data['git_commit'], self.first)

    def test_sync_reset_host_key_and_refs(self) -> None:
        Project.objects.filter(pk=self.project.pk).update(
            git_host_key='h ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl')
        base = f'{PROJECTS}{self.project.id}/'
        self.use(self.erin, self.team, PROJECT_PERMS)
        self.assertEqual(self.client.post(f'{base}sync/').status_code, 403)
        self.assertEqual(self.client.post(f'{PROJECTS}git-refs/', {'git_url': self.repo.url}).status_code, 403)
        self.assertEqual(len(self.client.get(base).data['git_host_key_fingerprints']), 1)

        self.use(self.bob, self.team, PROJECT_PERMS)
        with patch('ops.tasks.sync_project_task.apply_async') as task, self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f'{base}sync/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(task.call_args.kwargs['task_id'], response.data['task_id'])
        response = self.client.post(f'{base}reset-host-key/')
        self.assertEqual((response.status_code, response.data['git_host_key_fingerprints']), (200, []))

        git('tag', 'v1', cwd=self.repo.work)
        git('push', '-q', 'origin', 'v1', cwd=self.repo.work)
        response = self.client.post(f'{PROJECTS}git-refs/', {'git_url': self.repo.url}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data['branches'], response.data['tags']), (['main'], ['v1']))
        response = self.client.post(f'{PROJECTS}git-refs/', {'git_url': 'https://127.0.0.1/a.git'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)

    def test_changing_the_repository_resyncs(self) -> None:
        self.sync()
        self.use(self.bob, self.team, PROJECT_PERMS)
        url = f'{PROJECTS}{self.project.id}/'
        with patch('ops.tasks.sync_project_task.apply_async') as task, self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.patch(url, {'comment': 'x', 'sync_before_run': True}, format='json').status_code, 200)
            task.assert_not_called()
            response = self.client.patch(url, {'git_ref_type': 'commit', 'git_ref': self.first.upper()}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['git_ref'], self.first)
        task.assert_called_once()

    def test_deleting_the_workspace_deletes_git_projects_and_credentials(self) -> None:
        credential = Credential.objects.create(
            name='git', kind='git', inputs={'password': 'x' * 8}, workspace=self.team, creator=self.alice)
        Project.objects.filter(pk=self.project.pk).update(git_credential=credential)
        self.team.delete()
        self.assertFalse(Project.objects.filter(pk=self.project.pk).exists())
        self.assertFalse(Credential.objects.filter(pk=credential.pk).exists())

    def test_templates_need_a_synced_project_and_credentials_in_use_stay(self) -> None:
        credential = Credential.objects.create(
            name='git', kind='git', inputs={'password': 'x' * 8}, workspace=self.team, creator=self.alice)
        Project.objects.filter(pk=self.project.pk).update(git_credential=credential)
        from ops.tests.test_workspace_scope import ADHOC_PERMS
        self.use(self.bob, self.team, JOB_PERMS + ADHOC_PERMS + PROJECT_PERMS + ('ops.delete_credential',))
        data = {'name': 'pb', 'type': 'playbook', 'project': str(self.project.id), 'runas': 'ops',
                'runas_policy': 'skip', 'assets': [str(self.web.id)], 'is_periodic': False}
        response = self.client.post('/api/v1/ops/job-templates/', data, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('project', response.data)
        response = self.client.delete(f'/api/v1/ops/credentials/{credential.id}/')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('git-deploy', str(response.data))


class SyncBeforeRunTests(GitProjectTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.sync()
        Project.objects.filter(pk=self.project.pk).update(sync_before_run=True)
        self.job = self.make_job(self.bob, self.team, type=Types.playbook, args='', project=self.project, name='pb')

    def test_draft_form_uses_the_synced_project_parameters(self) -> None:
        self.use(self.bob, self.team, JOB_PERMS)
        Variable.objects.create(name='Draft only', var_name='draft_only', project=self.project, creator=self.bob,
                                required=True)
        response = self.client.get('/api/v1/ops/variables/form-data/', {'job': self.job.pk, 'draft': 1})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['parameters'], [])
        run = self.client.post('/api/v1/ops/job-executions/', {'job': str(self.job.pk), 'draft': True}, format='json')
        self.assertEqual(run.status_code, 201, run.data)
        execution = JobExecution.objects.get(pk=run.data['task_id'])
        self.assertEqual(execution.parameters, {})
        self.assertEqual(execution.project_revision.version, 1)

    def test_confirmed_run_syncs_at_preview_and_keeps_that_commit_in_the_queue(self) -> None:
        PlatformAutomation.objects.update_or_create(platform=self.platform, defaults={'ansible_enabled': True})
        WorkspaceAssetGrant.objects.create(
            workspace=self.team, asset=self.web, accounts=['ops'], actions=WorkspaceAssetAction.execute,
        )
        self.use(self.bob, self.team, JOB_PERMS)
        second = self.repo.commit({'main.yml': PLAY + '# two\n'})
        preview = self.client.post(f'/api/v1/ops/job-templates/{self.job.pk}/preview-run/', {}, format='json')
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertEqual(preview.data['versions']['project'], 2)
        response = self.client.post('/api/v1/ops/job-executions/', {
            'job': str(self.job.pk), 'revision': 1, 'preview_hash': preview.data['preview_hash'],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        third = self.repo.commit({'main.yml': PLAY + '# three\n'})
        execution = JobExecution.objects.get(pk=response.data['task_id'])
        sync_before_run(execution)
        execution.refresh_from_db()
        self.assertEqual(execution.project_revision.commit, second)

        execution.set_error('failed')
        url = f'/api/v1/ops/job-executions/{execution.pk}/'
        original = self.client.post(url + 'preview-retry/', {'scope': 'all'}, format='json')
        self.assertEqual(original.data['versions']['project'], 2)
        data = {'scope': 'all', 'revision': 'latest'}
        preview = self.client.post(url + 'preview-retry/', data, format='json')
        self.assertEqual(preview.data['versions']['project'], 3)
        self.repo.commit({'main.yml': PLAY + '# four\n'})
        retry = self.client.post(url + 'retry/', {**data, 'preview_hash': preview.data['preview_hash']}, format='json')
        self.assertEqual(retry.status_code, 201, retry.data)
        self.assertEqual(JobExecution.objects.get(pk=retry.data['id']).project_revision.commit, third)

    def test_runs_following_the_latest_revision_sync_first(self) -> None:
        execution = self.job.create_execution(self.bob)
        self.assertEqual(execution.project_revision.version, 1)
        second = self.repo.commit({'main.yml': PLAY + '# two\n'})
        sync_before_run(execution)
        execution = JobExecution.objects.get(pk=execution.pk)
        self.assertEqual((execution.project_revision.version, execution.project_revision.commit), (2, second))
        self.assertEqual(execution.current_job.project.work_dir, execution.project_revision.snapshot_dir)

        self.use(self.bob, self.team, JOB_PERMS)
        response = self.client.get(f'/api/v1/ops/job-executions/{execution.id}/')
        self.assertEqual(response.data['project_revision']['commit'], second)

    def test_pinned_revisions_and_retries_do_not_sync(self) -> None:
        self.job.project_revision = 1
        self.job.save()
        publish(self.job, self.bob)
        execution = self.job.create_execution(self.bob)
        self.repo.commit({'main.yml': PLAY + '# two\n'})
        sync_before_run(execution)
        self.assertEqual(self.project.latest_revision.version, 1)
        self.assertEqual(JobExecution.objects.get(pk=execution.pk).project_revision.version, 1)

        self.job.project_revision = None
        self.job.save()
        publish(self.job, self.bob)
        retry = self.job.create_execution(self.bob)
        retry.retry_of = execution
        sync_before_run(retry)
        self.project.refresh_from_db()
        self.assertEqual(self.project.latest_revision.version, 1)

    def test_failed_syncs_fail_the_run(self) -> None:
        execution = self.job.create_execution(self.bob)
        Project.objects.filter(pk=self.project.pk).update(git_url='https://127.0.0.1/a.git')
        with self.assertRaisesMessage(GitError, 'Syncing the Git project failed'):
            sync_before_run(execution)

    def test_projects_without_sync_before_run_are_not_synced(self) -> None:
        Project.objects.filter(pk=self.project.pk).update(sync_before_run=False)
        execution = self.job.create_execution(self.bob)
        self.repo.commit({'main.yml': PLAY + '# two\n'})
        with patch('ops.git_sync.sync_project') as sync:
            sync_before_run(execution)
        sync.assert_not_called()


class ManifestTests(GitProjectTestCase):
    path = '.jumpserver/manifest.json'

    def test_manifest_controls_script_and_pinned_job_inputs(self) -> None:
        from ops.revisions import resolve_run_revisions, revision_job, run_parameter_definitions
        data = {
            'version': 1, 'kind': 'script', 'name': 'Deployment', 'description': 'Test',
            'entry': 'bin/run.py', 'parameters': [
                {'name': 'VERSION', 'label': 'Version', 'type': 'text', 'required': True},
                {'name': 'ENV', 'type': 'select', 'options': ['dev', 'prod'], 'default': 'dev'},
                {'name': 'HTTP_PROXY', 'usage': 'environment'},
                {'name': 'REGISTRY', 'usage': 'credential', 'credential_kind': 'username_password'},
            ],
        }
        self.repo.commit({self.path: json.dumps(data), 'bin/run.py': 'print(1)', 'main.sh': 'echo other'})
        first = self.sync().revision
        self.assertEqual(self.project.kind, 'script')
        self.assertEqual(self.project.default_entry, 'bin/run.py')
        self.assertFalse(self.sync().created)
        self.assertEqual(first.content['parameters'][2]['extra_args'], {'usage': 'environment'})
        self.assertEqual(first.content['parameters'][3]['extra_args']['credential_kind'], 'username_password')
        job = self.make_job(self.bob, self.team, project=self.project, args='', module=None, project_revision=1)
        data.update(entry='main.sh', parameters=[{'name': 'NEW'}])
        self.repo.commit({self.path: json.dumps(data)})
        latest = self.sync().revision
        self.assertEqual(latest.content['parameters'][0]['var_name'], 'NEW')
        revisions = resolve_run_revisions(job)
        self.assertEqual(revision_job(job, revisions).args, 'print(1)')
        self.assertEqual(run_parameter_definitions(job, revisions)[1].default_value, 'dev')
        self.use(self.bob, self.team, PROJECT_PERMS)
        url = f'{PROJECTS}{self.project.pk}/'
        detail = self.client.get(url).data
        self.assertEqual(detail['manifest']['name'], 'Deployment')
        self.assertEqual(detail['variable'][0]['var_name'], 'NEW')
        self.assertEqual(self.client.get('/api/v1/ops/variables/form-data/', {'project': str(self.project.pk)})
                         .data['parameters'][0]['var_name'], 'NEW')
        for field in ({'default_entry': 'bin/run.py'}, {'variable': []}, {'kind': 'playbook'}):
            self.assertEqual(self.client.patch(url, field, format='json').status_code, 400)
        self.assertEqual(self.client.patch(url, {'comment': 'local'}, format='json').status_code, 200)

    def test_auto_detects_a_plain_script_repository_on_creation(self) -> None:
        from ops.tasks import sync_project_task
        self.repo.commit({'main.yml': None, 'check.py': 'print(1)'})
        self.use(self.bob, self.team, PROJECT_PERMS)
        with patch('ops.tasks.sync_project_task.apply_async') as task, self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(PROJECTS, {
                'name': 'auto', 'source_type': 'git', 'git_url': self.repo.url, 'git_ref': 'main',
            }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        result = sync_project_task(*task.call_args.args[0], **task.call_args.kwargs['kwargs'])
        self.assertTrue(result['ok'], result)
        obj = Project.objects.get(pk=response.data['id'])
        self.assertEqual(obj.kind, 'script')
        self.assertFalse(obj.manifest)

    def test_bad_commits_leave_the_previous_playbook_and_inputs_intact(self) -> None:
        Variable.objects.create(name='Manual', var_name='LOCAL', project=self.project, creator=self.bob)
        data = {'version': 1, 'kind': 'playbook', 'entry': 'main.yml', 'parameters': [{'name': 'VERSION'}]}
        self.repo.commit({self.path: json.dumps(data)})
        revision = self.sync().revision
        self.assertEqual([v['var_name'] for v in revision.content['parameters']], ['VERSION'])
        for invalid in ['{', json.dumps(dict(data, entry='missing.yml')), json.dumps(dict(data, version=2)),
                        json.dumps(dict(data, parameters=[{'name': 'TOKEN', 'type': 'secret', 'default': 'private'}]))]:
            self.repo.commit({self.path: invalid, 'main.yml': PLAY + '# changed'})
            with self.assertRaisesRegex(GitError, 'manifest.json'):
                self.sync()
            self.project.refresh_from_db()
            self.assertEqual(self.project.latest_revision, revision)
            self.assertEqual(self.project.git_commit, revision.commit)
            self.assertNotIn('private', self.project.sync_error)
            self.assertEqual(Path(self.project.work_dir, 'main.yml').read_text(), PLAY)
        self.repo.commit({self.path: None})
        manual = self.sync().revision
        self.assertNotIn('manifest', manual.content)
        self.assertEqual([v['var_name'] for v in manual.content['parameters']], ['LOCAL'])

    def test_failed_publication_restores_files_and_settings(self) -> None:
        from ops.revisions import RevisionError
        revision = self.sync().revision
        self.repo.commit({self.path: json.dumps({'version': 1, 'kind': 'playbook', 'entry': 'new.yml'}),
                          'new.yml': PLAY})
        with patch('ops.revisions.publish', side_effect=RevisionError({'files': 'publish error'})):
            with self.assertRaisesRegex(GitError, 'publish error'):
                self.sync()
        self.project.refresh_from_db()
        self.assertEqual(self.project.latest_revision, revision)
        self.assertEqual(self.project.default_entry, '')
        self.assertFalse(Path(self.project.work_dir, 'new.yml').exists())
        self.assertEqual(self.sync().revision.version, 2)

    def test_manifest_secret_does_not_pick_up_manual_defaults(self) -> None:
        from ops.revisions import resolve_run_revisions, run_parameter_definitions
        Variable.objects.create(name='Token', var_name='TOKEN', type='secret', secret_default='local-only',
                                project=self.project, creator=self.alice)
        self.repo.commit({self.path: json.dumps({
            'version': 1, 'kind': 'playbook', 'parameters': [{'name': 'TOKEN', 'type': 'secret'}],
        })})
        self.sync()
        job = self.make_job(self.bob, self.team, type=Types.playbook, project=self.project, args='')
        variables = run_parameter_definitions(job, resolve_run_revisions(job))
        self.assertEqual(len(variables), 1)
        self.assertIsNone(variables[0].secret_default)

    def test_validation(self) -> None:
        from ops.project_manifest import ManifestError, read_manifest
        path = Path(self.repo.work, self.path)
        path.parent.mkdir()
        for params in [
            [{'name': 'x'}, {'name': 'jms_x'}], [{'name': 'ansible_user'}], [{'name': 'x', 'required': 'false'}],
            [{'name': 'x', 'type': 'select', 'options': ['yes'], 'default': 'no'}],
            [{'name': 'x', 'usage': 'credential', 'credential_kind': 'generic', 'default': 'no'}],
            [{'name': 'x', 'usage': 'credential', 'credential_kind': 'unknown'}],
            [{'name': 'x', 'type': 'secret', 'secret_default': 'no'}],
        ]:
            path.write_text(json.dumps({'version': 1, 'kind': 'playbook', 'parameters': params}))
            with self.assertRaises(ManifestError):
                read_manifest(self.repo.work)

    def test_zip_imports_are_editable(self) -> None:
        from io import BytesIO
        from zipfile import ZipFile
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.use(self.bob, self.team, PROJECT_PERMS)
        for name, files, kind in [
            ('play', {'main.yml': PLAY}, 'playbook'),
            ('simple', {'one.sh': 'id'}, 'script'),
            ('both', {'main.yml': PLAY, 'check.py': 'print(1)', self.path: json.dumps({
                'version': 1, 'kind': 'script', 'entry': 'check.py', 'parameters': [{'name': 'REGION'}],
            })}, 'script'),
        ]:
            buffer = BytesIO()
            with ZipFile(buffer, 'w') as archive:
                for key, value in files.items():
                    archive.writestr(key, value)
            upload = SimpleUploadedFile(name + '.zip', buffer.getvalue(), content_type='application/zip')
            result = self.client.post(PROJECTS, {'path': upload}, format='multipart')
            self.assertEqual(result.status_code, 201, (name, result.data))
            obj = Project.objects.get(pk=result.data['id'])
            self.addCleanup(obj.path.delete, save=False)
            self.assertEqual(obj.kind, kind)
            self.assertIsNone(obj.manifest)
            if name == 'both':
                self.assertEqual(Variable.objects.get(project=obj).var_name, 'REGION')
                self.assertEqual(obj.default_entry, 'check.py')
