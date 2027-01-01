# ~*~ coding: utf-8 ~*~

from uuid import UUID

from django.conf import settings
from private_storage.models import PrivateFile

path_perms_map = {
    'xpack': 'none',
    'settings': 'none',
    'img': 'none',
    'replay': 'terminal.view_sessionreplay',
    'applets': 'terminal.view_applet',
    'virtual_apps': 'terminal.view_virtualapp',
    'playbooks': 'ops.view_project',
    'images': 'default'
}


def allow_replay_access(private_file):
    from orgs.utils import tmp_to_org, tmp_to_root_org
    from terminal.models import Session

    request = private_file.request
    if not request.user.is_authenticated or not request.user.is_active:
        return False

    # Authorize the actual storage key, including split recordings and index files.
    parts = private_file.relative_name.split('/')
    if parts[0] == settings.VENDOR:
        parts = parts[1:]
    if len(parts) not in (3, 4) or parts[0] != 'replay':
        return False
    if any(not part or part in ('.', '..') or '\\' in part for part in parts):
        return False
    session_name = parts[2] if len(parts) == 4 else parts[2].split('.', 1)[0]
    try:
        session_id = UUID(session_name)
    except ValueError:
        return False

    # Media requests do not carry the replay API's organization header.
    with tmp_to_root_org():
        session = Session.objects.filter(id=session_id).first()
    if session is None or parts[1] != session.date_start.strftime('%Y-%m-%d'):
        return False
    org = session.org
    if org is None:
        return False
    with tmp_to_org(org):
        if not request.user.has_perm('terminal.view_sessionreplay'):
            return False
    if len(parts) == 4:
        return parts[2] == str(session.id)
    suffixes = {*Session.SUFFIX_MAP.values(), '.gz', '.json', '.tar'}
    return parts[2] in {str(session.id) + suffix for suffix in suffixes}


def allow_access(private_file: PrivateFile) -> bool:
    request = private_file.request
    request_path = request.path_info
    path_list = request_path[1:].split('/', 3)
    if '..' in request_path or len(path_list) < 2:
        return False
    path_base = path_list[1]
    if path_base not in path_perms_map and len(path_list) > 2:
        vendor = path_list[1]
        if vendor == settings.VENDOR:
            path_base = path_list[2]
    path_perm = path_perms_map.get(path_base, None)

    if not path_perm:
        return False
    if path_perm == 'none':
        return True
    if request.user.is_authenticated and request.session.session_key:
        from common.sessions import policy_locked

        if policy_locked(request.session.login_policy):
            return False
    if path_base == 'playbooks':
        from ops.models import Project
        from ops.workspace_scope import has_resource_perm
        from workspaces.const import WorkspaceAction

        if not request.user.is_authenticated or not request.user.has_perms([path_perm]):
            return False
        # The uploaded archive of a project is readable by whoever can read the project.
        projects = Project.objects.filter(path=private_file.relative_name).select_related('workspace')
        return any(has_resource_perm(p, request.user, WorkspaceAction.view) for p in projects)
    if path_base == 'replay':
        return allow_replay_access(private_file)
    if request.user.has_perms([path_perm]):
        return True
    if path_perm == 'default':
        return request.user.is_authenticated and request.user.is_staff
    return False
