import json
import threading
from datetime import datetime
from flask import Blueprint, request, jsonify
from flask_login import login_required
from models import db, GiteaServer, MirrorAuditLog, MirrorConfig
from services.mirror_progress import mirror_progress_for_response
from services.mirror_service import PUSH_MIRROR_MODE, is_deprecated_config

mirror_bp = Blueprint('mirror', __name__)


def config_to_dict(c):
    data = {
        'id': c.id,
        'source_server_id': c.source_server_id,
        'source_server_name': c.source_server.name if c.source_server else '',
        'target_server_id': c.target_server_id,
        'target_server_name': c.target_server.name if c.target_server else '',
        'sync_mode': c.sync_mode,
        'sync_interval': c.sync_interval,
        'sync_on_commit': c.sync_on_commit,
        'deprecated': is_deprecated_config(c),
        'enabled': c.enabled,
        'status': c.status,
        'last_sync_at': c.last_sync_at.isoformat() if c.last_sync_at else None,
        'last_sync_status': c.last_sync_status,
        'last_sync_log': c.last_sync_log,
        'total_repos': c.total_repos,
        'synced_repos': c.synced_repos,
        'failed_repos': c.failed_repos,
        'created_at': c.created_at.isoformat() if c.created_at else None,
    }
    data.update(mirror_progress_for_response(c))
    return data


def audit_log_to_dict(log):
    return {
        'id': log.id,
        'mirror_config_id': log.mirror_config_id,
        'repo_name': log.repo_name,
        'action': log.action,
        'reason': log.reason,
        'status': log.status,
        'detail': log.detail,
        'created_at': log.created_at.isoformat() if log.created_at else None,
    }


@mirror_bp.route('/mirrors', methods=['GET'])
@login_required
def list_mirrors():
    configs = MirrorConfig.query.order_by(MirrorConfig.created_at.desc()).all()
    return jsonify([config_to_dict(c) for c in configs])


@mirror_bp.route('/mirrors', methods=['POST'])
@login_required
def create_mirror():
    data = request.get_json()
    if not data:
        return jsonify({'error': 'No data'}), 400

    source_id, target_id = data.get('source_server_id'), data.get('target_server_id')
    if type(source_id) is not int or type(target_id) is not int or source_id == target_id:
        return jsonify({'error': '请选择两个不同的 Gitea 实例'}), 400
    if not db.session.get(GiteaServer, source_id) or not db.session.get(GiteaServer, target_id):
        return jsonify({'error': '源或目标 Gitea 实例不存在'}), 404
    if MirrorConfig.query.filter_by(source_server_id=source_id, target_server_id=target_id, sync_mode=PUSH_MIRROR_MODE).first():
        return jsonify({'error': '此来源与目标已有镜像配置'}), 409

    c = MirrorConfig(
        source_server_id=source_id,
        target_server_id=target_id,
        sync_mode=PUSH_MIRROR_MODE,
        sync_interval=data.get('sync_interval', 30),
        sync_on_commit=data.get('sync_on_commit', True),
        enabled=data.get('enabled', True),
        created_at=datetime.utcnow(),
    )
    db.session.add(c)
    db.session.commit()
    return jsonify(config_to_dict(c)), 201


@mirror_bp.route('/mirrors/<int:cid>', methods=['PUT'])
@login_required
def update_mirror(cid):
    c = MirrorConfig.query.get_or_404(cid)
    data = request.get_json()
    if not data:
        return jsonify({'error': 'No data'}), 400

    if is_deprecated_config(c):
        return jsonify({'error': '旧 pull mirror/git clone 镜像配置已弃用，请删除后重新创建 Push Mirror'}), 400

    for f in ['sync_interval', 'sync_on_commit', 'enabled']:
        if f in data:
            setattr(c, f, data[f])
    c.sync_mode = PUSH_MIRROR_MODE
    db.session.commit()
    return jsonify(config_to_dict(c))


@mirror_bp.route('/mirrors/<int:cid>', methods=['DELETE'])
@login_required
def delete_mirror(cid):
    MirrorConfig.query.get_or_404(cid)
    from services.mirror_service import delete_mirror_config
    result = delete_mirror_config(cid)
    return jsonify(result), 200 if result['ok'] else 409


@mirror_bp.route('/mirrors/<int:cid>/setup', methods=['POST'])
@login_required
def setup_mirror(cid):
    c = MirrorConfig.query.get_or_404(cid)
    if is_deprecated_config(c):
        return jsonify({'error': '旧 pull mirror/git clone 镜像配置已弃用，请删除后重新创建 Push Mirror'}), 400

    def run():
        from app import create_app
        app = create_app()
        with app.app_context():
            from services.mirror_service import setup_mirror as _setup
            _setup(cid)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return jsonify({'ok': True})


@mirror_bp.route('/mirrors/<int:cid>/sync', methods=['POST'])
@login_required
def sync_mirror(cid):
    c = MirrorConfig.query.get_or_404(cid)
    if is_deprecated_config(c):
        return jsonify({'error': '旧 pull mirror/git clone 镜像配置已弃用，请删除后重新创建 Push Mirror'}), 400

    def run():
        from app import create_app
        app = create_app()
        with app.app_context():
            from services.mirror_service import sync_mirror as _sync
            _sync(cid)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return jsonify({'ok': True})


@mirror_bp.route('/mirrors/<int:cid>/status', methods=['GET'])
@login_required
def mirror_status(cid):
    from services.mirror_service import get_mirror_status
    return jsonify(get_mirror_status(cid))


@mirror_bp.route('/mirrors/<int:cid>/audit-logs', methods=['GET'])
@login_required
def mirror_audit_logs(cid):
    MirrorConfig.query.get_or_404(cid)
    limit = request.args.get('limit', 200, type=int)
    limit = min(max(limit or 200, 1), 500)
    logs = MirrorAuditLog.query.filter_by(mirror_config_id=cid)\
        .order_by(MirrorAuditLog.created_at.desc())\
        .limit(limit)\
        .all()
    return jsonify([audit_log_to_dict(log) for log in logs])


@mirror_bp.route('/mirrors/<int:cid>/sync-repo/<path:repo_name>', methods=['POST'])
@login_required
def sync_repo(cid, repo_name):
    from services.mirror_service import sync_single_repo
    success, error = sync_single_repo(cid, repo_name)
    if success:
        return jsonify({'ok': True})
    return jsonify({'error': error}), 400


@mirror_bp.route('/mirrors/<int:cid>/repositories/<int:repo_id>/target', methods=['PUT'])
@login_required
def set_repo_target(cid, repo_id):
    MirrorConfig.query.get_or_404(cid)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': '请提供中心仓库路径'}), 400
    from services.mirror_service import set_repo_target as change_target
    success, error = change_target(cid, repo_id, data.get('target_path'))
    if success:
        return jsonify({'ok': True})
    return jsonify({'error': error}), 409
