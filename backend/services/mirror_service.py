import fcntl
import logging
import re
from contextlib import contextmanager
from datetime import datetime
from functools import wraps
from pathlib import Path
from urllib.parse import quote

import requests
from sqlalchemy import and_, or_
from sqlalchemy.dialects.sqlite import insert

from models import db, GiteaServer, MirrorAuditLog, MirrorConfig, MirrorRepoStatus, MirrorTargetOwner
from services.mirror_progress import update_mirror_progress


PUSH_MIRROR_MODE = 'push_mirror'
DEPRECATED_MIRROR_MODES = {'gitea_mirror', 'pull_mirror', 'git_clone'}
MISSING_SOURCE_STATUS = 'missing_source'
TARGET_CONFLICT_STATUS = 'target_conflict'


class MirrorServiceError(Exception):
    pass


class MirrorTargetConflict(MirrorServiceError):
    def __init__(self, path, repo_id, reason):
        super().__init__(f'中心路径 {path} {reason}，请选择其他路径')
        self.path = path
        self.repo_id = repo_id
        self.observed_address = ''


@contextmanager
def mirror_config_lock(config_id):
    database = db.engine.url.database
    if not database or database == ':memory:':
        yield True
        return
    # 同一配置可由不同 Gunicorn worker 接收，锁覆盖远端修改与本地记账。
    lock_path = Path(database).resolve().parent / f'.mirror-config-{config_id}.lock'
    with lock_path.open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True


def _locked_config(busy_result):
    def decorate(operation):
        @wraps(operation)
        def run(config_id, *args, **kwargs):
            with mirror_config_lock(config_id) as acquired:
                if acquired:
                    return operation(config_id, *args, **kwargs)
            return busy_result
        return run
    return decorate


def _stage_percent(start, end, index, total):
    total = max(int(total or 0), 1)
    index = max(0, min(int(index or 0), total))
    return int(round(start + (end - start) * index / total))


def _ensure_url(url):
    if not url.startswith(('http://', 'https://')):
        url = 'http://' + url
    return url.rstrip('/')


def _instance_key(server):
    if server.instance_identity:
        return f'{server.host.lower()}:{server.instance_identity}'
    return _ensure_url(server.gitea_url)


def _validate_target_path(path):
    if isinstance(path, str):
        path = path.strip()
        parts = path.split('/')
        if (len(path) <= 500 and 2 <= len(parts) <= 21
                and all(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,99}', part)
                        and '..' not in part and not part.lower().endswith(('.', '.git')) for part in parts[:-1])
                and re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', parts[-1])
                and re.search(r'[A-Za-z0-9]', parts[-1]) and '..' not in parts[-1]
                and not parts[-1].lower().endswith(('.git', '.wiki', '.rss'))):
            return path
    raise MirrorServiceError('请输入有效的群组/仓库路径，子群组用 / 分隔')


def _is_deprecated_mode(mode):
    return mode in DEPRECATED_MIRROR_MODES or mode != PUSH_MIRROR_MODE


def is_deprecated_config(config):
    return bool(config and _is_deprecated_mode(config.sync_mode))


def _api_headers(server):
    return {'Authorization': f'token {server.api_token}'}


def _compact(text, limit=500):
    text = str(text or '').strip()
    if len(text) <= limit:
        return text
    half = max(100, limit // 2)
    return text[:half] + '\n... <truncated> ...\n' + text[-half:]


def _audit(config_id, repo_name, action, reason, status='success', detail=''):
    db.session.add(MirrorAuditLog(
        mirror_config_id=config_id,
        repo_name=(repo_name or '')[:300],
        action=action,
        reason=_compact(reason, 1000),
        status=status,
        detail=_compact(detail, 2000),
        created_at=datetime.utcnow(),
    ))


def _split_repo_name(full_name):
    parts = (full_name or '').split('/', 1)
    if len(parts) != 2:
        raise MirrorServiceError('Invalid repo name')
    return parts[0], parts[1]


def _api_request(server, method, path, expected=(200,), timeout=30, **kwargs):
    url = f'{_ensure_url(server.gitea_url)}{path}'
    try:
        resp = requests.request(
            method,
            url,
            headers=_api_headers(server),
            timeout=timeout,
            **kwargs,
        )
    except Exception as e:
        raise MirrorServiceError(f'{method} {url} 请求失败: {e}')

    if resp.status_code not in expected:
        body = _compact(getattr(resp, 'text', ''), 1000)
        message = f'{method} {url} 返回 HTTP {resp.status_code}'
        if body:
            message += f': {body}'
        raise MirrorServiceError(message)

    if resp.status_code == 204:
        return {}
    try:
        return resp.json()
    except Exception:
        return {}


def _get_all_repos(server):
    repos = []
    page = 1
    while True:
        data = _api_request(
            server,
            'GET',
            '/api/v1/repos/search',
            params={'page': page, 'limit': 50},
            expected=(200,),
            timeout=30,
        )
        items = data.get('data', [])
        if not isinstance(items, list):
            raise MirrorServiceError('/api/v1/repos/search 返回结构异常')
        if not items:
            break
        repos.extend(items)
        if len(items) < 50:
            break
        page += 1
    return repos


def _get_token_login(server):
    data = _api_request(server, 'GET', '/api/v1/user', expected=(200,), timeout=10)
    login = data.get('login') or data.get('username') or data.get('name')
    if not login:
        raise MirrorServiceError(f'{server.name} API token 无法读取当前用户')
    return login


def _repo_path(owner, repo):
    return f'/api/v1/repos/{quote(owner, safe="")}/{quote(repo, safe="")}'


def _target_repo_url(target, full_name):
    return f'{_ensure_url(target.gitea_url)}/{full_name}.git'


def _native_capabilities(server):
    try:
        data = _api_request(server, 'GET', '/api/v1/governance/capabilities', expected=(200,), timeout=10)
    except MirrorServiceError:
        return None
    return data if data.get('hierarchical_groups') is True else None


def _supports_internal_visibility(capabilities):
    return 'internal' in (capabilities or {}).get('repository_visibility', [])


def _visibility_value(value, private=False):
    if isinstance(value, int) and 0 <= value <= 2:
        return value
    return {'public': 0, 'limited': 1, 'internal': 1, 'private': 2}.get(str(value or '').lower(), 2 if private else 0)


def _ensure_native_group_path(server, group_path, visibility):
    parent_id = 0
    leaf = None
    current = []
    for slug in group_path.split('/'):
        current.append(slug)
        path = '/'.join(current)
        leaf = _find_native_group(server, parent_id, path)
        if leaf is None:
            try:
                leaf = _api_request(
                    server, 'POST', '/api/v1/governance/groups', expected=(200, 201), timeout=15,
                    json={'name': slug, 'path': slug, 'parent_id': parent_id, 'visibility': visibility},
                )
            except MirrorServiceError:
                # 另一来源可能刚创建了同一个父群组。
                leaf = _find_native_group(server, parent_id, path)
                if leaf is None:
                    raise
        parent_id = int(leaf.get('id') or 0)
        if parent_id <= 0:
            raise MirrorServiceError('目标层级群组返回结构异常')
    return leaf


def _find_native_group(server, parent_id, path):
    after_id = 0
    while True:
        page = _api_request(
            server, 'GET', '/api/v1/governance/groups', expected=(200,), timeout=15,
            params={'parent_id': parent_id, 'after_id': after_id},
        )
        for item in page:
            if (item.get('full_path') or '').lower() == path.lower():
                return item
        if len(page) < 100:
            return None
        after_id = int(page[-1].get('id') or 0)


def _repo_visibility(repo):
    if repo.get('internal'):
        return 1
    return 2 if repo.get('private') else 0


def _assert_target_visibility(source_repo, target_repo):
    if _repo_visibility(target_repo) < _repo_visibility(source_repo):
        raise MirrorServiceError('目标仓库可见性比源仓库更开放，已拒绝配置镜像')


def _get_repo_or_none(server, owner, repo_name):
    try:
        return _api_request(server, 'GET', _repo_path(owner, repo_name), expected=(200,), timeout=15)
    except MirrorServiceError as e:
        if 'HTTP 404' in str(e):
            return None
        raise


def _ensure_org_exists(server, org_name):
    org_path = quote(org_name, safe='')
    try:
        _api_request(server, 'GET', f'/api/v1/orgs/{org_path}', expected=(200,), timeout=10)
        return
    except MirrorServiceError:
        pass

    _api_request(
        server,
        'POST',
        '/api/v1/orgs',
        json={'username': org_name, 'full_name': org_name},
        expected=(200, 201),
        timeout=10,
    )


def _ensure_target_repo(target, repo_info, config_id, override='', target_repo_id=0):
    requested_path = override or repo_info.get('full_path') or repo_info['full_name']
    group_path, repo_name = requested_path.rsplit('/', 1)
    capabilities = _native_capabilities(target) if override or repo_info.get('full_path') or repo_info.get('internal') else None
    if repo_info.get('internal') and not _supports_internal_visibility(capabilities):
        raise MirrorServiceError('目标 Gitea 不支持项目 internal 可见性，已拒绝创建公开镜像')

    if target_repo_id:
        repo = _api_request(target, 'GET', f'/api/v1/repositories/{int(target_repo_id)}', timeout=15)
        return repo, False

    personal = not override and '/' not in group_path and group_path.lower() == _get_token_login(target).lower()
    native_group = not personal and bool(capabilities)
    owner = group_path
    if native_group:
        visibility = 2 if override else _visibility_value(
            (repo_info.get('owner') or {}).get('visibility'), _repo_visibility(repo_info) == 2,
        )
        group = _ensure_native_group_path(target, group_path, visibility)
        owner = group.get('compatibility_name') or ''
        if not owner:
            raise MirrorServiceError('目标层级群组缺少兼容仓库所有者')
    elif '/' in group_path:
        raise MirrorServiceError('目标 Gitea 不支持层级群组，不能使用多级中心路径')

    repo = _get_repo_or_none(target, owner, repo_name)
    if repo:
        return repo, False

    payload = {
        'name': repo_name,
        'private': _repo_visibility(repo_info) == 2,
        'internal': bool(repo_info.get('internal')),
        'description': repo_info.get('description', '') or '',
        'auto_init': False,
    }
    if personal:
        create_path = '/api/v1/user/repos'
    else:
        if not native_group:
            try:
                _ensure_org_exists(target, owner)
            except MirrorServiceError:
                _api_request(target, 'GET', f'/api/v1/orgs/{quote(owner, safe="")}', timeout=10)
        create_path = f'/api/v1/org/{quote(owner, safe="")}/repos'

    try:
        repo = _api_request(target, 'POST', create_path, json=payload, expected=(200, 201))
    except MirrorServiceError:
        repo = _get_repo_or_none(target, owner, repo_name)
        if repo:
            return repo, False
        raise
    _audit(config_id, repo_info['full_name'], 'create_target_repo', '创建中心镜像仓库',
           detail=f'target_repo_id={repo.get("id", 0)}; 路径={requested_path}')
    return repo, True


def _legacy_holders(target, target_repo_id):
    return db.session.query(MirrorRepoStatus, MirrorConfig).join(
        MirrorConfig, MirrorConfig.id == MirrorRepoStatus.mirror_config_id,
    ).filter(
        MirrorRepoStatus.target_repo_id == target_repo_id,
        MirrorConfig.target_server_id == target.id,
        MirrorConfig.sync_mode == PUSH_MIRROR_MODE,
    ).all()


def _check_target(source, target, status, target_repo_id, path):
    for other, other_config in _legacy_holders(target, target_repo_id):
        if other.id != status.id and (
            other_config.source_server_id != source.id or other.source_repo_id != status.source_repo_id
        ):
            raise MirrorTargetConflict(path, target_repo_id, '已关联另一来源的镜像')

    claim = db.session.get(MirrorTargetOwner, (_instance_key(target), target_repo_id))
    if claim and (claim.source_instance, claim.source_repo_id) != (_instance_key(source), status.source_repo_id):
        raise MirrorTargetConflict(path, target_repo_id, '已由另一来源使用')
    return claim


def _claim_target(source, target, status, target_repo_id, path, *, created=False, verified_legacy=False):
    claim = _check_target(source, target, status, target_repo_id, path)
    if not claim and not (created or verified_legacy):
        raise MirrorTargetConflict(path, target_repo_id, '已有仓库且未确认属于此来源')
    if not claim:
        # Gitea 仓库 ID 在改名后保持不变，并发创建只允许一个来源持有。
        db.session.execute(insert(MirrorTargetOwner).values(
            target_instance=_instance_key(target), target_repo_id=target_repo_id,
            source_instance=_instance_key(source), source_repo_id=status.source_repo_id,
        ).on_conflict_do_nothing())
        _check_target(source, target, status, target_repo_id, path)


def _list_push_mirrors(source, owner, repo_name):
    mirrors, page = [], 1
    while True:
        data = _api_request(
            source, 'GET', f'{_repo_path(owner, repo_name)}/push_mirrors',
            params={'page': page, 'limit': 30},
        )
        if not isinstance(data, list):
            raise MirrorServiceError('源 Gitea 返回的 Push Mirror 列表无效')
        mirrors.extend(data)
        if len(data) < 30:
            return mirrors
        page += 1


def _remote_address(mirror):
    return (mirror.get('remote_address') or '').rstrip('/')


def _sync_push_mirror_repo(source, owner, repo_name):
    _api_request(
        source,
        'POST',
        f'{_repo_path(owner, repo_name)}/push_mirrors-sync',
        expected=(200, 201, 202, 204),
        timeout=30,
    )


def _delete_push_mirror_remote(source, owner, repo_name, remote_name):
    _api_request(
        source,
        'DELETE',
        f'{_repo_path(owner, repo_name)}/push_mirrors/{quote(remote_name, safe="")}',
        expected=(204,),
        timeout=30,
    )


def _detach_mirror(source, status, mirrors, *, keep_address=''):
    owner, repo_name = _split_repo_name(status.repo_name)
    removed = set()
    for mirror in mirrors:
        name = mirror.get('remote_name')
        address = _remote_address(mirror)
        if not name or (keep_address and address == keep_address):
            continue
        if name != status.remote_name and (not status.target_address or address != status.target_address):
            continue
        _delete_push_mirror_remote(source, owner, repo_name, name)
        removed.add(name)
        _audit(status.mirror_config_id, status.repo_name, 'update_push_mirror', '解除旧 Push Mirror',
               detail=f'remote_name={name}')
    status.remote_name = ''
    return [mirror for mirror in mirrors if mirror.get('remote_name') not in removed]


def _block_target(source, status, conflict):
    status.target_path = conflict.path
    status.status = TARGET_CONFLICT_STATUS
    status.error_msg = str(conflict)
    if status.target_repo_id == conflict.repo_id or (not status.target_repo_id and conflict.observed_address):
        if not status.target_address:
            status.target_address = conflict.observed_address
        # 旧版本可能在原生 remote 创建后才记录 ID。解除前保留它对共享目标的占用。
        status.target_repo_id = conflict.repo_id
        owner, repo_name = _split_repo_name(status.repo_name)
        try:
            _detach_mirror(source, status, _list_push_mirrors(source, owner, repo_name))
            status.target_repo_id = 0
            status.target_address = ''
        except MirrorServiceError as error:
            status.error_msg = f'{conflict}。旧推送未解除，请重试或在源站暂停旧推送。{error}'
    _audit(status.mirror_config_id, status.repo_name, 'target_conflict', status.error_msg, 'skipped')


def _target_address(target, repo_info, target_repo, path):
    clone_url = target_repo.get('clone_url') or (
        target_repo['html_url'].rstrip('/') + '.git' if target_repo.get('html_url') else ''
    )
    if not clone_url and (repo_info.get('full_path') or len(path.split('/')) > 2):
        raise MirrorServiceError('层级目标仓库缺少实际 clone_url')
    return (clone_url or _target_repo_url(target, path)).rstrip('/')


def _guard_managed_remotes(source, status, mirrors):
    # Gitea 的同步接口会推送该源仓的所有 remote，先检查 Manager 已记录的其他路径。
    names = {mirror.get('remote_name') for mirror in mirrors}
    addresses = {_remote_address(mirror) for mirror in mirrors}
    pairs = db.session.query(MirrorRepoStatus, MirrorConfig).join(
        MirrorConfig, MirrorConfig.id == MirrorRepoStatus.mirror_config_id,
    ).filter(
        MirrorConfig.source_server_id == source.id,
        MirrorConfig.sync_mode == PUSH_MIRROR_MODE,
        or_(MirrorRepoStatus.source_repo_id == status.source_repo_id,
            and_(MirrorRepoStatus.source_repo_id == 0, MirrorRepoStatus.repo_name == status.repo_name)),
        MirrorRepoStatus.id != status.id,
    )
    for other, config in pairs:
        if not ((other.remote_name and other.remote_name in names)
                or (other.target_address and other.target_address in addresses)):
            continue
        if not config.target_server or not other.target_repo_id or other.status == TARGET_CONFLICT_STATUS:
            raise MirrorServiceError('此源仓库还有待处理的旧镜像，请先刷新或解决冲突')
        try:
            _check_target(source, config.target_server, other, other.target_repo_id, other.target_path or other.repo_name)
        except MirrorTargetConflict as error:
            raise MirrorServiceError(f'此源仓库还有其他冲突镜像，请先处理。{error}') from error


def _ensure_push_mirror(source, target, repo_info, config, status, requested_override=None):
    full_name = repo_info['full_name']
    owner, repo_name = _split_repo_name(full_name)
    current_override = status.target_path_override or ''
    override = current_override if requested_override is None else requested_override
    binding_id = status.target_repo_id if override == current_override else 0
    target_repo, created = _ensure_target_repo(target, repo_info, config.id, override, binding_id)
    target_repo_id = target_repo.get('id')
    if not target_repo_id:
        raise MirrorServiceError('中心 Gitea 未返回仓库 ID')
    path = target_repo.get('full_path') or target_repo.get('full_name') or override or status.source_path
    if override and not binding_id and path.lower() != override.lower():
        raise MirrorTargetConflict(override, target_repo_id, '指向另一个仓库')
    if created:
        _claim_target(source, target, status, target_repo_id, path, created=True)
        db.session.commit()
    address = _target_address(target, repo_info, target_repo, path)
    if status.target_repo_id == target_repo_id and not status.target_address:
        status.target_address = address
    mirrors = _list_push_mirrors(source, owner, repo_name)
    existing = next((mirror for mirror in mirrors if _remote_address(mirror) == address), None)
    legacy = bool(status.remote_name and any(
        status.remote_name == mirror.get('remote_name') and (
            binding_id == target_repo_id or _remote_address(mirror) == address
        ) for mirror in mirrors
    ))
    try:
        _claim_target(source, target, status, target_repo_id, path, verified_legacy=legacy)
    except MirrorTargetConflict as error:
        if existing:
            error.observed_address = address
        raise
    _assert_target_visibility(repo_info, target_repo)

    # 按实际地址先解除旧路径，保留用户配置的其他镜像。
    mirrors = _detach_mirror(source, status, mirrors, keep_address=address)
    status.target_repo_id = target_repo_id
    status.target_path = path
    status.target_path_override = override
    status.target_address = address
    status.remote_name = existing.get('remote_name', '') if existing else ''
    db.session.commit()

    _guard_managed_remotes(source, status, mirrors)
    if not existing:
        mirror = _api_request(
            source, 'POST', f'{_repo_path(owner, repo_name)}/push_mirrors', expected=(200, 201),
            json={
                'remote_address': address,
                'remote_username': _get_token_login(target),
                'remote_password': target.api_token,
                'interval': f'{int(config.sync_interval or 30)}m',
                'sync_on_commit': bool(config.sync_on_commit),
            },
        )
        status.remote_name = mirror.get('remote_name') or ''
        if not status.remote_name:
            raise MirrorServiceError('源 Gitea 未返回 Push Mirror 远端名称，请刷新修复')
        _audit(config.id, full_name, 'create_push_mirror', '创建源仓库到中心的 Push Mirror',
               detail=f'remote_name={status.remote_name}')
        db.session.commit()
    _sync_push_mirror_repo(source, owner, repo_name)
    _audit(config.id, full_name, 'sync_push_mirror', '已同步镜像到中心仓库',
           detail=f'remote_name={status.remote_name}')


def _sync_existing(source, target, status):
    if not status.source_repo_id or not status.target_repo_id:
        raise MirrorServiceError('缺少已验证的镜像绑定，请先刷新/修复')
    source_repo = _api_request(source, 'GET', f'/api/v1/repositories/{status.source_repo_id}', timeout=15)
    if source_repo.get('full_name') != status.repo_name:
        raise MirrorServiceError('源仓库路径已变更，请先刷新/修复')
    target_repo = _api_request(target, 'GET', f'/api/v1/repositories/{status.target_repo_id}', timeout=15)
    path = target_repo.get('full_path') or target_repo.get('full_name') or status.target_path or status.repo_name
    address = _target_address(target, source_repo, target_repo, path)
    if not status.target_address:
        status.target_address = address
    owner, repo_name = _split_repo_name(status.repo_name)
    mirrors = _list_push_mirrors(source, owner, repo_name)
    selected = next((mirror for mirror in mirrors if _remote_address(mirror) == address), None)
    _claim_target(source, target, status, status.target_repo_id, path, verified_legacy=bool(
        selected and selected.get('remote_name') == status.remote_name,
    ))
    _assert_target_visibility(source_repo, target_repo)
    if not selected or not selected.get('remote_name'):
        raise MirrorServiceError('源仓库当前未绑定已确认的目标，请先刷新/修复')
    _guard_managed_remotes(source, status, mirrors)
    status.target_path = path
    status.target_address = address
    status.remote_name = selected['remote_name']
    db.session.commit()
    _sync_push_mirror_repo(source, owner, repo_name)


def _mirror_counts(config_id):
    repos = MirrorRepoStatus.query.filter_by(mirror_config_id=config_id).all()
    total = len(repos)
    synced = sum(1 for r in repos if r.status == 'success')
    failed = sum(1 for r in repos if r.status in {'failed', MISSING_SOURCE_STATUS, TARGET_CONFLICT_STATUS})
    return total, synced, failed


@_locked_config(None)
def setup_mirror(config_id):
    config = MirrorConfig.query.get(config_id)
    if not config:
        return

    if is_deprecated_config(config):
        config.status = 'failed'
        config.last_sync_status = 'failed'
        config.last_sync_log = '旧 pull mirror/git clone 镜像配置已弃用，请删除后重新创建 Push Mirror'
        update_mirror_progress(config, 'failed', '刷新/修复失败', 100, config.last_sync_log, reset_current=True)
        return

    source = GiteaServer.query.get(config.source_server_id)
    target = GiteaServer.query.get(config.target_server_id)
    if not source or not target:
        config.status = 'failed'
        config.last_sync_status = 'failed'
        config.last_sync_log = 'Source or target server not found'
        update_mirror_progress(config, 'failed', '刷新/修复失败', 100, config.last_sync_log, reset_current=True)
        return

    config.status = 'syncing'
    config.sync_mode = PUSH_MIRROR_MODE
    update_mirror_progress(config, 'prepare', '正在准备刷新/修复镜像配置', 3, '', reset_current=True)

    logs = []

    try:
        update_mirror_progress(config, 'scan_source', '正在读取源 Gitea 仓库列表', 8, source.name)
        repos = _get_all_repos(source)
    except Exception as e:
        config.status = 'failed'
        config.last_sync_status = 'failed'
        config.last_sync_log = str(e)[:1000]
        update_mirror_progress(config, 'failed', '刷新/修复失败', 100, config.last_sync_log, reset_current=True)
        return

    config.total_repos = len(repos)
    update_mirror_progress(config, 'scan_source', '源仓库列表读取完成', 10, f'共发现 {len(repos)} 个仓库')

    existing_statuses = MirrorRepoStatus.query.filter_by(mirror_config_id=config_id).all()
    by_source_id = {
        s.source_repo_id: s
        for s in existing_statuses
        if s.source_repo_id
    }
    by_name = {s.repo_name: s for s in existing_statuses}
    processed_ids = set()
    repo_total = len(repos)

    for index, repo_info in enumerate(repos, start=1):
        full_name = repo_info.get('full_name', '')
        if not full_name:
            continue
        update_mirror_progress(
            config,
            'reconcile_repo',
            f'正在修复镜像 {index}/{repo_total}',
            _stage_percent(10, 90, index - 1, repo_total),
            f'{full_name} - 准备处理',
            current_repo_name=full_name,
            current_repo_index=index,
            current_repo_total=repo_total,
        )
        source_repo_id = repo_info.get('id', 0) or 0
        status = by_source_id.get(source_repo_id) if source_repo_id else None
        if status:
            if status.repo_name != full_name:
                _audit(
                    config_id,
                    full_name,
                    'discover_repo',
                    '源仓库 source_repo_id 未变但 full_name 已变化，判定为仓库改名',
                    'success',
                    f'source_repo_id={source_repo_id}; old={status.repo_name}; new={full_name}',
                )
                status.repo_name = full_name
        else:
            status = by_name.get(full_name)
            if status and status.source_repo_id and status.source_repo_id != source_repo_id:
                status = None
            if status and source_repo_id and not status.source_repo_id:
                status.source_repo_id = source_repo_id
                _audit(
                    config_id,
                    full_name,
                    'discover_repo',
                    '旧镜像记录缺少 source_repo_id，按相同仓库路径回填源仓库 ID',
                    'success',
                    f'source_repo_id={source_repo_id}; repo={full_name}',
                )

        if not status:
            status = MirrorRepoStatus(
                mirror_config_id=config_id,
                repo_name=full_name,
                source_repo_id=source_repo_id,
                status='pending',
                sync_mode=PUSH_MIRROR_MODE,
                created_at=datetime.utcnow(),
            )
            db.session.add(status)
            db.session.commit()
            _audit(
                config_id,
                full_name,
                'discover_repo',
                '刷新源 Gitea 仓库列表时发现新增仓库',
                'success',
                f'source_repo_id={source_repo_id}; repo={full_name}',
            )
        elif source_repo_id:
            status.source_repo_id = source_repo_id

        was_conflicted = status.status == TARGET_CONFLICT_STATUS
        status.status = 'syncing'
        status.source_path = repo_info.get('full_path') or full_name
        status.sync_mode = PUSH_MIRROR_MODE
        status.error_msg = ''
        db.session.commit()
        processed_ids.add(status.id)

        try:
            update_mirror_progress(
                config,
                'reconcile_repo',
                f'正在修复镜像 {index}/{repo_total}',
                _stage_percent(10, 90, index - 1, repo_total),
                f'{full_name} - 确保目标仓库和 Push Mirror',
                current_repo_name=full_name,
                current_repo_index=index,
                current_repo_total=repo_total,
            )
            if not status.source_repo_id:
                raise MirrorServiceError('源 Gitea 未返回仓库 ID')
            _ensure_push_mirror(source, target, repo_info, config, status)
            status.status = 'success'
            status.last_sync_at = datetime.utcnow()
            logs.append(f'OK {full_name}')
            update_mirror_progress(
                config,
                'reconcile_repo',
                f'正在修复镜像 {index}/{repo_total}',
                _stage_percent(10, 90, index, repo_total),
                f'{full_name} - 修复/同步完成',
                current_repo_name=full_name,
                current_repo_index=index,
                current_repo_total=repo_total,
            )
        except Exception as e:
            if isinstance(e, MirrorTargetConflict):
                _block_target(source, status, e)
            else:
                status.status = TARGET_CONFLICT_STATUS if was_conflicted else 'failed'
                status.error_msg = str(e)[:1000]
            error = str(e)
            logs.append(f'FAIL {full_name}: {_compact(error, 500)}')
            update_mirror_progress(
                config,
                'reconcile_repo',
                f'正在修复镜像 {index}/{repo_total}',
                _stage_percent(10, 90, index, repo_total),
                f'{full_name} - 失败: {_compact(error, 180)}',
                current_repo_name=full_name,
                current_repo_index=index,
                current_repo_total=repo_total,
            )
            logging.warning(
                '[PushMirror] setup repo failed - config_id=%d repo=%s error=%s',
                config_id,
                full_name,
                error,
            )

        db.session.commit()

    stale_statuses = MirrorRepoStatus.query.filter_by(mirror_config_id=config_id).all()
    stale_to_mark = [s for s in stale_statuses if s.id not in processed_ids]
    stale_total = len(stale_to_mark)
    for stale_index, status in enumerate(stale_to_mark, start=1):
        update_mirror_progress(
            config,
            'mark_missing_source',
            f'正在标记源缺失 {stale_index}/{stale_total}',
            _stage_percent(90, 96, stale_index - 1, stale_total),
            f'{status.repo_name} - 源仓库不存在或不可见',
            current_repo_name=status.repo_name,
            current_repo_index=stale_index,
            current_repo_total=stale_total,
        )
        status.status = MISSING_SOURCE_STATUS
        status.error_msg = '源仓库不存在或当前 token 不可见，gitea-manager 保留记录和目标仓库以便审计'
        _audit(
            config_id,
            status.repo_name,
            'mark_missing_source',
            '刷新源 Gitea 仓库列表后未发现该仓库，按策略标记失效并保留记录',
            'success',
            f'source_repo_id={status.source_repo_id}; repo={status.repo_name}',
        )
        logs.append(f'MISSING {status.repo_name}: 源仓库不存在或不可见')
        db.session.commit()
        update_mirror_progress(
            config,
            'mark_missing_source',
            f'正在标记源缺失 {stale_index}/{stale_total}',
            _stage_percent(90, 96, stale_index, stale_total),
            f'{status.repo_name} - 已标记为源缺失',
            current_repo_name=status.repo_name,
            current_repo_index=stale_index,
            current_repo_total=stale_total,
        )

    total, synced, failed = _mirror_counts(config_id)
    config.total_repos = total
    config.synced_repos = synced
    config.failed_repos = failed
    config.status = 'success' if failed == 0 else 'partial'
    config.last_sync_at = datetime.utcnow()
    config.last_sync_status = 'success' if failed == 0 else 'failed'
    config.last_sync_log = '\n'.join(logs[-50:])
    update_mirror_progress(
        config,
        'completed' if failed == 0 else 'completed_partial',
        '刷新/修复完成' if failed == 0 else '刷新/修复完成，部分仓库需要处理',
        100,
        f'成功 {synced}/{total}，失败或缺失 {failed}',
        reset_current=True,
    )
    logging.info(
        '[PushMirror] setup complete - config_id=%d synced=%d failed=%d log=%s',
        config_id,
        synced,
        failed,
        _compact(config.last_sync_log, 2000),
    )


@_locked_config(None)
def sync_mirror(config_id):
    config = MirrorConfig.query.get(config_id)
    if not config:
        return

    if is_deprecated_config(config):
        config.status = 'failed'
        config.last_sync_status = 'failed'
        config.last_sync_log = '旧 pull mirror/git clone 镜像配置已弃用，请删除后重新创建 Push Mirror'
        update_mirror_progress(config, 'failed', '同步失败', 100, config.last_sync_log, reset_current=True)
        return

    source = GiteaServer.query.get(config.source_server_id)
    target = GiteaServer.query.get(config.target_server_id)
    if not source or not target:
        config.status = 'failed'
        config.last_sync_status = 'failed'
        config.last_sync_log = 'Source or target server not found'
        update_mirror_progress(config, 'failed', '同步失败', 100, config.last_sync_log, reset_current=True)
        return

    config.status = 'syncing'
    update_mirror_progress(config, 'prepare', '正在准备同步镜像', 3, '', reset_current=True)

    repos = MirrorRepoStatus.query.filter_by(mirror_config_id=config_id).all()
    repo_total = len(repos)
    synced = 0
    failed = 0
    logs = []

    if repo_total == 0:
        config.synced_repos = 0
        config.failed_repos = 0
        config.last_sync_at = datetime.utcnow()
        config.last_sync_status = 'success'
        config.last_sync_log = '没有可同步的仓库'
        config.status = 'success'
        update_mirror_progress(config, 'completed', '同步完成', 100, '没有可同步的仓库', reset_current=True)
        return

    for index, repo in enumerate(repos, start=1):
        update_mirror_progress(
            config,
            'sync_repo',
            f'正在同步 {index}/{repo_total}',
            _stage_percent(5, 95, index - 1, repo_total),
            f'{repo.repo_name} - 准备同步',
            current_repo_name=repo.repo_name,
            current_repo_index=index,
            current_repo_total=repo_total,
        )
        if repo.status == MISSING_SOURCE_STATUS:
            failed += 1
            message = '源仓库不存在或当前 token 不可见，普通同步跳过该仓库'
            repo.error_msg = message
            logs.append(f'SKIP {repo.repo_name}: {message}')
            update_mirror_progress(
                config,
                'skip_missing_source',
                f'正在同步 {index}/{repo_total}',
                _stage_percent(5, 95, index, repo_total),
                f'{repo.repo_name} - 跳过：源仓库不存在或不可见',
                current_repo_name=repo.repo_name,
                current_repo_index=index,
                current_repo_total=repo_total,
            )
            _audit(
                config_id,
                repo.repo_name,
                'skip_missing_source',
                '普通同步只处理有效镜像记录，missing_source 需要先刷新修复或人工确认',
                'skipped',
                f'source_repo_id={repo.source_repo_id}; repo={repo.repo_name}',
            )
            db.session.commit()
            continue

        if repo.status == TARGET_CONFLICT_STATUS:
            failed += 1
            logs.append(f'SKIP {repo.repo_name}: {repo.error_msg}')
            continue
        try:
            _sync_existing(source, target, repo)
            synced += 1
            repo.status = 'success'
            repo.error_msg = ''
            repo.last_sync_at = datetime.utcnow()
            logs.append(f'OK {repo.repo_name}')
            update_mirror_progress(
                config,
                'sync_repo',
                f'正在同步 {index}/{repo_total}',
                _stage_percent(5, 95, index, repo_total),
                f'{repo.repo_name} - 同步完成',
                current_repo_name=repo.repo_name,
                current_repo_index=index,
                current_repo_total=repo_total,
            )
            _audit(
                config_id,
                repo.repo_name,
                'sync_push_mirror',
                '用户触发普通同步，镜像记录有效，执行 push mirror 同步',
                'success',
                f'remote_name={repo.remote_name}; repo={repo.repo_name}',
            )
        except Exception as e:
            failed += 1
            if isinstance(e, MirrorTargetConflict):
                _block_target(source, repo, e)
            else:
                repo.status = 'failed'
                repo.error_msg = str(e)[:1000]
            error = str(e)
            logs.append(f'FAIL {repo.repo_name}: {_compact(error, 500)}')
            update_mirror_progress(
                config,
                'sync_repo',
                f'正在同步 {index}/{repo_total}',
                _stage_percent(5, 95, index, repo_total),
                f'{repo.repo_name} - 失败: {_compact(error, 180)}',
                current_repo_name=repo.repo_name,
                current_repo_index=index,
                current_repo_total=repo_total,
            )
            _audit(
                config_id,
                repo.repo_name,
                'sync_push_mirror',
                '用户触发普通同步，但 push mirror 同步失败',
                'failed',
                error,
            )
            logging.warning(
                '[PushMirror] sync repo failed - config_id=%d repo=%s error=%s',
                config_id,
                repo.repo_name,
                error,
            )
        db.session.commit()

    config.synced_repos = synced
    config.failed_repos = failed
    config.last_sync_at = datetime.utcnow()
    config.last_sync_status = 'success' if failed == 0 else 'failed'
    config.last_sync_log = '\n'.join(logs[-50:])
    config.status = 'success' if failed == 0 else 'partial'
    update_mirror_progress(
        config,
        'completed' if failed == 0 else 'completed_partial',
        '同步完成' if failed == 0 else '同步完成，部分仓库失败或跳过',
        100,
        f'成功 {synced}/{repo_total}，失败或跳过 {failed}',
        reset_current=True,
    )


@_locked_config((False, '该镜像配置正在处理，请稍后重试'))
def sync_single_repo(config_id, repo_name):
    config = MirrorConfig.query.get(config_id)
    if not config:
        return False, 'Config not found'
    if is_deprecated_config(config):
        return False, '旧 pull mirror/git clone 镜像配置已弃用，请删除后重新创建 Push Mirror'

    source = GiteaServer.query.get(config.source_server_id)
    target = GiteaServer.query.get(config.target_server_id)
    repo = MirrorRepoStatus.query.filter_by(mirror_config_id=config_id, repo_name=repo_name).order_by(MirrorRepoStatus.id.desc()).first()
    if not source or not target or not repo:
        return False, 'Repo not found'
    if repo.status == TARGET_CONFLICT_STATUS:
        return False, repo.error_msg or '中心路径冲突，请为此仓库指定其他路径'
    if repo.status == MISSING_SOURCE_STATUS:
        message = '源仓库不存在或当前 token 不可见，普通同步跳过该仓库'
        repo.error_msg = message
        config.status = 'partial'
        config.last_sync_at = datetime.utcnow()
        config.last_sync_status = 'failed'
        config.last_sync_log = f'SKIP {repo.repo_name}: {message}'
        update_mirror_progress(
            config,
            'skip_missing_source',
            '正在同步 1/1',
            100,
            f'{repo.repo_name} - 跳过：源仓库不存在或不可见',
            current_repo_name=repo.repo_name,
            current_repo_index=1,
            current_repo_total=1,
        )
        _audit(
            config_id,
            repo.repo_name,
            'skip_missing_source',
            '用户触发单仓库同步，但记录为 missing_source，需要先刷新修复或人工确认',
            'skipped',
            f'source_repo_id={repo.source_repo_id}; repo={repo.repo_name}',
        )
        db.session.commit()
        return False, message

    try:
        config.status = 'syncing'
        update_mirror_progress(
            config,
            'sync_repo',
            '正在同步 1/1',
            5,
            f'{repo.repo_name} - 准备同步',
            current_repo_name=repo.repo_name,
            current_repo_index=1,
            current_repo_total=1,
        )
        _sync_existing(source, target, repo)
        repo.status = 'success'
        repo.error_msg = ''
        repo.last_sync_at = datetime.utcnow()
        _audit(
            config_id,
            repo.repo_name,
            'sync_push_mirror',
            '用户触发单仓库同步，镜像记录有效，执行 push mirror 同步',
            'success',
            f'remote_name={repo.remote_name}; repo={repo.repo_name}',
        )
        config.total_repos, config.synced_repos, config.failed_repos = _mirror_counts(config_id)
        config.status = 'partial' if config.failed_repos else 'success'
        config.last_sync_at = datetime.utcnow()
        config.last_sync_status = 'success'
        config.last_sync_log = f'OK {repo.repo_name}'
        update_mirror_progress(config, 'completed', '同步完成', 100, f'{repo.repo_name} - 同步完成', reset_current=True)
        return True, ''
    except Exception as e:
        if isinstance(e, MirrorTargetConflict):
            _block_target(source, repo, e)
        else:
            repo.status = 'failed'
            repo.error_msg = str(e)[:1000]
        config.total_repos, config.synced_repos, config.failed_repos = _mirror_counts(config_id)
        _audit(
            config_id,
            repo.repo_name,
            'sync_push_mirror',
            '用户触发单仓库同步，但 push mirror 同步失败',
            'failed',
            str(e),
        )
        config.status = 'partial'
        config.last_sync_at = datetime.utcnow()
        config.last_sync_status = 'failed'
        config.last_sync_log = f'FAIL {repo.repo_name}: {_compact(str(e), 500)}'
        update_mirror_progress(config, 'failed', '同步失败', 100, f'{repo.repo_name} - 失败: {_compact(str(e), 180)}', reset_current=True)
        return False, str(e)[:500]


@_locked_config((False, '该镜像配置正在处理，请稍后重试'))
def set_repo_target(config_id, repo_id, requested_path):
    config = db.session.get(MirrorConfig, config_id)
    status = db.session.get(MirrorRepoStatus, repo_id)
    if not config or not status or status.mirror_config_id != config_id or is_deprecated_config(config):
        return False, '镜像仓库不存在或配置已弃用'
    if status.status != TARGET_CONFLICT_STATUS:
        return False, '仅可为路径冲突的仓库指定其他路径'

    source, target = config.source_server, config.target_server
    if not source or not target or not status.source_repo_id:
        return False, '无法确认来源仓库，请先刷新/修复'
    try:
        path = _validate_target_path(requested_path)
        if path.lower() == (status.target_path or '').lower() and path.lower() != (status.target_path_override or '').lower():
            return False, '请输入不同于冲突路径的中心路径'
        repo_info = _api_request(source, 'GET', f'/api/v1/repositories/{status.source_repo_id}', timeout=15)
        status.repo_name = repo_info['full_name']
        status.source_path = repo_info.get('full_path') or status.repo_name
        _ensure_push_mirror(source, target, repo_info, config, status, requested_override=path)
    except MirrorServiceError as error:
        if status.target_path_override:
            status.error_msg = str(error)[:1000]
        db.session.commit()
        return False, str(error)[:1000]

    status.status = 'success'
    status.error_msg = ''
    status.last_sync_at = datetime.utcnow()
    _audit(config_id, status.repo_name, 'set_target_path', '管理员指定新的中心镜像路径', detail=status.target_path)
    config.total_repos, config.synced_repos, config.failed_repos = _mirror_counts(config_id)
    config.status = 'partial' if config.failed_repos else 'success'
    config.last_sync_at = status.last_sync_at
    config.last_sync_status = 'failed' if config.failed_repos else 'success'
    config.last_sync_log = f'OK {status.source_path} -> {status.target_path}'
    update_mirror_progress(
        config, 'completed_partial' if config.failed_repos else 'completed', '已保存目标路径并同步',
        100, f'成功 {config.synced_repos}/{config.total_repos}', reset_current=True,
    )
    return True, ''


@_locked_config({'ok': False, 'error': '该镜像配置正在处理，请稍后重试'})
def delete_mirror_config(config_id):
    config = MirrorConfig.query.get(config_id)
    if not config:
        return {'ok': True, 'cleanup_errors': []}

    cleanup_errors = []
    source = GiteaServer.query.get(config.source_server_id)
    repos = MirrorRepoStatus.query.filter_by(mirror_config_id=config_id).all()
    if config.sync_mode == PUSH_MIRROR_MODE:
        for repo in repos:
            if not (repo.remote_name or repo.target_address):
                continue
            try:
                if not source:
                    raise MirrorServiceError('源服务器不可用')
                if repo.source_repo_id:
                    current = _api_request(source, 'GET', f'/api/v1/repositories/{repo.source_repo_id}', timeout=15)
                    repo.repo_name = current['full_name']
                owner, repo_name = _split_repo_name(repo.repo_name)
                _detach_mirror(source, repo, _list_push_mirrors(source, owner, repo_name))
                repo.target_address = ''
                repo.status = 'failed'
                repo.error_msg = '已解除旧 Push Mirror'
                db.session.commit()
            except MirrorServiceError as error:
                cleanup_errors.append(f'{repo.repo_name}: {error}')

    if cleanup_errors:
        return {'ok': False, 'error': '有旧推送未解除，已保留镜像配置', 'cleanup_errors': cleanup_errors}

    MirrorRepoStatus.query.filter_by(mirror_config_id=config_id).delete()
    db.session.delete(config)
    db.session.commit()
    return {'ok': True, 'cleanup_errors': cleanup_errors}


def get_mirror_status(config_id):
    repos = MirrorRepoStatus.query.filter_by(mirror_config_id=config_id).all()
    return [{
        'id': r.id,
        'repo_name': r.repo_name,
        'source_path': r.source_path or r.repo_name,
        'target_path': r.target_path or r.target_path_override or r.source_path or r.repo_name,
        'source_repo_id': r.source_repo_id,
        'target_repo_id': r.target_repo_id,
        'remote_name': r.remote_name,
        'status': r.status,
        'sync_mode': r.sync_mode,
        'last_sync_at': r.last_sync_at.isoformat() if r.last_sync_at else None,
        'error_msg': r.error_msg,
    } for r in repos]
