from flask import Flask, request, jsonify
from flask_cors import CORS
from config import SECRET_KEY, DATABASE_URL, INIT_PASSWORD, INTEGRATION_SERVICE_TOKEN, INTEGRATION_ENABLED
from models import db, Setting, User
from auth import init_auth
import os
import logging

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)


def create_app():
    app = Flask(__name__)
    app.config['INTEGRATION_ENABLED'] = INTEGRATION_ENABLED
    if INTEGRATION_ENABLED and not INTEGRATION_SERVICE_TOKEN.strip():
        raise RuntimeError('启用外部集成时必须配置 INTEGRATION_SERVICE_TOKEN')
    from access.runtime import signing_key, configure_transport
    app.secret_key = signing_key(SECRET_KEY, DATABASE_URL)
    configure_transport(app)
    app.config['SQLALCHEMY_DATABASE_URI'] = DATABASE_URL
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
    if DATABASE_URL.startswith('sqlite:'):
        app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'connect_args': {'timeout': 30}}
    # 浏览器管理接口同源；机器接口自行校验签名，不开放凭据跨域。

    db.init_app(app)
    init_auth(app)

    from access import models as access_models
    from access import scopes as access_scopes
    from access import statistics as access_statistics
    from engineering_activity import models as engineering_activity_models
    from svn_migration import models as svn_migration_models
    from git_migration import models as git_migration_models
    from services.database_startup import database_startup_lock
    with app.app_context(), database_startup_lock(app):
        import sqlalchemy.exc
        db.create_all()

        server_columns = {row[1] for row in db.session.execute(db.text('PRAGMA table_info(gitea_servers)'))} if DATABASE_URL.startswith('sqlite:') else set()
        for sql in [
            'ALTER TABLE git_migration_inventories ADD COLUMN capture_code BOOLEAN NOT NULL DEFAULT 0',
            'ALTER TABLE backups ADD COLUMN progress_current BIGINT',
            'ALTER TABLE backups ADD COLUMN progress_total BIGINT',
            "ALTER TABLE backups ADD COLUMN progress_unit VARCHAR(20) DEFAULT ''",
            "ALTER TABLE backups ADD COLUMN progress_item VARCHAR(1000) DEFAULT ''",
            'ALTER TABLE backups ADD COLUMN progress_step_started_at DATETIME',
            "ALTER TABLE backups ADD COLUMN progress_stage VARCHAR(50) DEFAULT ''",
            "ALTER TABLE backups ADD COLUMN progress_label VARCHAR(100) DEFAULT ''",
            'ALTER TABLE backups ADD COLUMN progress_percent INTEGER DEFAULT 0',
            "ALTER TABLE backups ADD COLUMN progress_detail TEXT DEFAULT ''",
            'ALTER TABLE backups ADD COLUMN progress_updated_at DATETIME',
            'ALTER TABLE restore_tasks ADD COLUMN progress_current BIGINT',
            'ALTER TABLE restore_tasks ADD COLUMN progress_total BIGINT',
            "ALTER TABLE restore_tasks ADD COLUMN progress_unit VARCHAR(20) DEFAULT ''",
            "ALTER TABLE restore_tasks ADD COLUMN progress_item VARCHAR(1000) DEFAULT ''",
            'ALTER TABLE restore_tasks ADD COLUMN progress_step_started_at DATETIME',
            "ALTER TABLE backups ADD COLUMN diagnostic_id VARCHAR(100) NOT NULL DEFAULT ''",
            "ALTER TABLE backups ADD COLUMN recovery_token VARCHAR(32) NOT NULL DEFAULT ''",
            'ALTER TABLE backups ADD COLUMN recovery_pending BOOLEAN NOT NULL DEFAULT 0',
            "ALTER TABLE backups ADD COLUMN failure_stage VARCHAR(50) NOT NULL DEFAULT ''",
            'ALTER TABLE backups ADD COLUMN failure_at DATETIME',
            "ALTER TABLE backups ADD COLUMN source_recovery_info JSON NOT NULL DEFAULT '{}'",
            'ALTER TABLE backups ADD COLUMN source_export_id INTEGER REFERENCES backup_exports(id)',
            'ALTER TABLE backups ADD COLUMN transfer_origin_id INTEGER',
            'ALTER TABLE backups ADD COLUMN source_stopped_at DATETIME',
            'ALTER TABLE backups ADD COLUMN source_restored_at DATETIME',
            'ALTER TABLE backups ADD COLUMN actions_warning JSON',
            "ALTER TABLE backups ADD COLUMN archive_sha256 VARCHAR(64) NOT NULL DEFAULT ''",
            'ALTER TABLE backups ADD COLUMN archive_parts JSON',
            'ALTER TABLE scheduled_tasks ADD COLUMN fast_restore_target_id INTEGER',
            'ALTER TABLE scheduled_tasks ADD COLUMN reuse_source_chunks BOOLEAN NOT NULL DEFAULT 0',
            'CREATE INDEX IF NOT EXISTS ix_backups_source_export_id ON backups(source_export_id)',
            "ALTER TABLE restore_tasks ADD COLUMN diagnostic_id VARCHAR(100) NOT NULL DEFAULT ''",
            "ALTER TABLE gitea_servers ADD COLUMN connection_mode VARCHAR(20) NOT NULL DEFAULT 'ssh'",
            "ALTER TABLE gitea_servers ADD COLUMN instance_identity VARCHAR(200) NOT NULL DEFAULT ''",
            "ALTER TABLE policy_templates ADD COLUMN organization_id INTEGER",
            "ALTER TABLE policy_templates ADD COLUMN organization_name VARCHAR(100) DEFAULT ''",
            "ALTER TABLE policy_templates ADD COLUMN identities_json TEXT DEFAULT '{}'",
            "ALTER TABLE policy_templates ADD COLUMN source_json TEXT DEFAULT '{}'",
            "ALTER TABLE policy_batches ADD COLUMN scope_json TEXT DEFAULT '{}'",
            "ALTER TABLE policy_repo_results ADD COLUMN access_json TEXT DEFAULT '{}'",
            "ALTER TABLE gitea_servers ADD COLUMN is_local BOOLEAN DEFAULT 0",
            "ALTER TABLE gitea_servers ADD COLUMN disk_usage VARCHAR(100) DEFAULT ''",
            "ALTER TABLE backups ADD COLUMN source_api_token VARCHAR(200) DEFAULT ''",
            "ALTER TABLE backups ADD COLUMN commit_snapshot_status VARCHAR(20) DEFAULT ''",
            "ALTER TABLE backups ADD COLUMN commit_snapshot_repo_count INTEGER DEFAULT 0",
            "ALTER TABLE backups ADD COLUMN commit_snapshot_error TEXT DEFAULT ''",
            "ALTER TABLE backups ADD COLUMN commit_snapshot_collected_at DATETIME",
            "ALTER TABLE schedule_logs ADD COLUMN backup_status VARCHAR(20) DEFAULT ''",
            "ALTER TABLE schedule_logs ADD COLUMN backup_id INTEGER",
            "ALTER TABLE schedule_logs ADD COLUMN backup_filename VARCHAR(500) DEFAULT ''",
            "ALTER TABLE schedule_logs ADD COLUMN backup_error TEXT DEFAULT ''",
            "ALTER TABLE schedule_logs ADD COLUMN restore_results TEXT DEFAULT '[]'",
            "CREATE TABLE IF NOT EXISTS schedule_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, schedule_task_id INTEGER NOT NULL, status VARCHAR(20) NOT NULL DEFAULT 'running', log TEXT DEFAULT '', backup_status VARCHAR(20) DEFAULT '', backup_id INTEGER, backup_filename VARCHAR(500) DEFAULT '', backup_error TEXT DEFAULT '', restore_results TEXT DEFAULT '[]', started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, completed_at DATETIME)",
            "CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY AUTOINCREMENT, alert_type VARCHAR(30) NOT NULL, server_id INTEGER NOT NULL REFERENCES gitea_servers(id), server_name VARCHAR(100) NOT NULL, message TEXT DEFAULT '', status VARCHAR(20) NOT NULL DEFAULT 'active', source_id INTEGER DEFAULT 0, resolved_at DATETIME, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS restore_verifications (id INTEGER PRIMARY KEY AUTOINCREMENT, restore_task_id INTEGER NOT NULL REFERENCES restore_tasks(id), status VARCHAR(20) NOT NULL DEFAULT 'pending', total_repos INTEGER DEFAULT 0, matched_repos INTEGER DEFAULT 0, mismatch_repos INTEGER DEFAULT 0, mismatch_details TEXT DEFAULT '[]', verified_at DATETIME, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS restore_step_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, restore_task_id INTEGER NOT NULL REFERENCES restore_tasks(id), step_key VARCHAR(50) NOT NULL, label VARCHAR(100) NOT NULL, status VARCHAR(20) NOT NULL DEFAULT 'running', detail TEXT DEFAULT '', metrics_json TEXT DEFAULT '{}', exit_code INTEGER, stdout_tail TEXT DEFAULT '', stderr_tail TEXT DEFAULT '', remote_job_dir VARCHAR(1000) DEFAULT '', elapsed_ms BIGINT DEFAULT 0, started_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, completed_at DATETIME)",
            "CREATE INDEX IF NOT EXISTS ix_restore_step_logs_task_id ON restore_step_logs (restore_task_id)",
            "CREATE TABLE IF NOT EXISTS backup_repo_commits (id INTEGER PRIMARY KEY AUTOINCREMENT, backup_id INTEGER NOT NULL REFERENCES backups(id), repo_name VARCHAR(300) NOT NULL, commit_count INTEGER DEFAULT 0, latest_commit_sha VARCHAR(40) DEFAULT '', commit_ids_hash VARCHAR(64) DEFAULT '', commit_ids TEXT DEFAULT '', collected_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS mirror_configs (id INTEGER PRIMARY KEY AUTOINCREMENT, source_server_id INTEGER NOT NULL REFERENCES gitea_servers(id), target_server_id INTEGER NOT NULL REFERENCES gitea_servers(id), sync_mode VARCHAR(20) NOT NULL DEFAULT 'push_mirror', sync_interval INTEGER DEFAULT 30, sync_on_commit BOOLEAN DEFAULT 1, enabled BOOLEAN DEFAULT 1, status VARCHAR(20) DEFAULT 'pending', last_sync_at DATETIME, last_sync_status VARCHAR(20) DEFAULT '', last_sync_log TEXT DEFAULT '', total_repos INTEGER DEFAULT 0, synced_repos INTEGER DEFAULT 0, failed_repos INTEGER DEFAULT 0, progress_stage VARCHAR(50) DEFAULT '', progress_label VARCHAR(100) DEFAULT '', progress_percent INTEGER DEFAULT 0, progress_detail TEXT DEFAULT '', progress_updated_at DATETIME, current_repo_name VARCHAR(300) DEFAULT '', current_repo_index INTEGER DEFAULT 0, current_repo_total INTEGER DEFAULT 0, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS mirror_repo_status (id INTEGER PRIMARY KEY AUTOINCREMENT, mirror_config_id INTEGER NOT NULL REFERENCES mirror_configs(id), repo_name VARCHAR(300) NOT NULL, source_repo_id INTEGER DEFAULT 0, target_repo_id INTEGER DEFAULT 0, remote_name VARCHAR(100) DEFAULT '', status VARCHAR(20) DEFAULT 'pending', sync_mode VARCHAR(20) DEFAULT '', last_sync_at DATETIME, error_msg TEXT DEFAULT '', created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS mirror_audit_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, mirror_config_id INTEGER NOT NULL REFERENCES mirror_configs(id), repo_name VARCHAR(300) NOT NULL DEFAULT '', action VARCHAR(50) NOT NULL, reason TEXT DEFAULT '', status VARCHAR(20) NOT NULL DEFAULT 'success', detail TEXT DEFAULT '', created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)",
            "ALTER TABLE mirror_configs ADD COLUMN sync_on_commit BOOLEAN DEFAULT 1",
            "ALTER TABLE mirror_configs ADD COLUMN progress_stage VARCHAR(50) DEFAULT ''",
            "ALTER TABLE mirror_configs ADD COLUMN progress_label VARCHAR(100) DEFAULT ''",
            "ALTER TABLE mirror_configs ADD COLUMN progress_percent INTEGER DEFAULT 0",
            "ALTER TABLE mirror_configs ADD COLUMN progress_detail TEXT DEFAULT ''",
            "ALTER TABLE mirror_configs ADD COLUMN progress_updated_at DATETIME",
            "ALTER TABLE mirror_configs ADD COLUMN current_repo_name VARCHAR(300) DEFAULT ''",
            "ALTER TABLE mirror_configs ADD COLUMN current_repo_index INTEGER DEFAULT 0",
            "ALTER TABLE mirror_configs ADD COLUMN current_repo_total INTEGER DEFAULT 0",
            "ALTER TABLE mirror_repo_status ADD COLUMN remote_name VARCHAR(100) DEFAULT ''",
            "ALTER TABLE mirror_repo_status ADD COLUMN source_repo_id INTEGER DEFAULT 0",
            "ALTER TABLE mirror_repo_status ADD COLUMN target_repo_id INTEGER DEFAULT 0",
            "ALTER TABLE mirror_repo_status ADD COLUMN source_path VARCHAR(500) DEFAULT ''",
            "ALTER TABLE mirror_repo_status ADD COLUMN target_path VARCHAR(500) DEFAULT ''",
            "ALTER TABLE mirror_repo_status ADD COLUMN target_path_override VARCHAR(500) DEFAULT ''",
            "ALTER TABLE mirror_repo_status ADD COLUMN target_address VARCHAR(1000) DEFAULT ''",
            "CREATE INDEX IF NOT EXISTS ix_mirror_repo_status_target ON mirror_repo_status (target_repo_id, mirror_config_id)",
            "CREATE INDEX IF NOT EXISTS ix_mirror_repo_status_source ON mirror_repo_status (source_repo_id, mirror_config_id)",
            "CREATE TABLE IF NOT EXISTS repo_statistics (id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER NOT NULL REFERENCES gitea_servers(id), repo_name VARCHAR(300) NOT NULL, commit_count INTEGER DEFAULT 0, code_lines INTEGER DEFAULT 0, doc_lines INTEGER DEFAULT 0, other_lines INTEGER DEFAULT 0, code_files INTEGER DEFAULT 0, doc_files INTEGER DEFAULT 0, other_files INTEGER DEFAULT 0, language_breakdown TEXT DEFAULT '{}', last_commit_sha VARCHAR(40) DEFAULT '', last_commit_date DATETIME, snapshot_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)",
            "CREATE TABLE IF NOT EXISTS commit_statistics (id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER NOT NULL REFERENCES gitea_servers(id), period_type VARCHAR(20) NOT NULL, period_key VARCHAR(20) NOT NULL, commit_count INTEGER DEFAULT 0, repo_count INTEGER DEFAULT 0, author_count INTEGER DEFAULT 0, top_authors TEXT DEFAULT '[]', code_lines_added INTEGER DEFAULT 0, code_lines_deleted INTEGER DEFAULT 0, doc_lines_added INTEGER DEFAULT 0, doc_lines_deleted INTEGER DEFAULT 0, snapshot_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)",
            "ALTER TABLE backups ADD COLUMN source_server_name VARCHAR(100) DEFAULT ''",
            "ALTER TABLE restore_tasks ADD COLUMN target_server_name VARCHAR(100) DEFAULT ''",
            "ALTER TABLE restore_tasks ADD COLUMN progress_stage VARCHAR(50) DEFAULT ''",
            "ALTER TABLE restore_tasks ADD COLUMN progress_label VARCHAR(100) DEFAULT ''",
            "ALTER TABLE restore_tasks ADD COLUMN progress_percent INTEGER DEFAULT 0",
            "ALTER TABLE restore_tasks ADD COLUMN progress_detail TEXT DEFAULT ''",
            "ALTER TABLE restore_tasks ADD COLUMN progress_updated_at DATETIME",
            "ALTER TABLE scheduled_tasks ADD COLUMN progress_stage VARCHAR(50) DEFAULT ''",
            "ALTER TABLE scheduled_tasks ADD COLUMN progress_label VARCHAR(100) DEFAULT ''",
            "ALTER TABLE scheduled_tasks ADD COLUMN progress_percent INTEGER DEFAULT 0",
            "ALTER TABLE scheduled_tasks ADD COLUMN progress_detail TEXT DEFAULT ''",
            "ALTER TABLE scheduled_tasks ADD COLUMN progress_updated_at DATETIME",
            "ALTER TABLE scheduled_tasks ADD COLUMN current_backup_id INTEGER",
            "ALTER TABLE scheduled_tasks ADD COLUMN current_restore_task_id INTEGER",
            "ALTER TABLE scheduled_tasks ADD COLUMN current_restore_index INTEGER DEFAULT 0",
            "ALTER TABLE scheduled_tasks ADD COLUMN current_restore_total INTEGER DEFAULT 0",
            "CREATE TABLE IF NOT EXISTS author_statistics (id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER NOT NULL REFERENCES gitea_servers(id), author_name VARCHAR(200) NOT NULL, author_email VARCHAR(300) DEFAULT '', repo_name VARCHAR(300) NOT NULL, commit_count INTEGER DEFAULT 0, additions INTEGER DEFAULT 0, deletions INTEGER DEFAULT 0, first_commit_date DATETIME, last_commit_date DATETIME, snapshot_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, CONSTRAINT uq_author_repo UNIQUE (server_id, author_name, repo_name))",
            "CREATE TABLE IF NOT EXISTS commit_message_rules (id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER NOT NULL REFERENCES gitea_servers(id), name VARCHAR(100) NOT NULL, pattern TEXT NOT NULL, reject_message TEXT DEFAULT '', enabled BOOLEAN DEFAULT 1, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at DATETIME)",
            "CREATE TABLE IF NOT EXISTS commit_gate_assignments (id INTEGER PRIMARY KEY AUTOINCREMENT, server_id INTEGER NOT NULL REFERENCES gitea_servers(id), repo_name VARCHAR(300) NOT NULL, rule_id INTEGER NOT NULL REFERENCES commit_message_rules(id), install_status VARCHAR(20) DEFAULT 'pending', install_log TEXT DEFAULT '', applied_at DATETIME, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, CONSTRAINT uq_commit_gate_repo UNIQUE (server_id, repo_name))",
            "ALTER TABLE commit_gate_assignments ADD COLUMN repo_id INTEGER NOT NULL DEFAULT 0",
            "ALTER TABLE approval_policies ADD COLUMN native_uninstall_token_hash VARCHAR(64) NOT NULL DEFAULT ''",
            "CREATE TABLE IF NOT EXISTS integration_service_tokens (id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(100) NOT NULL UNIQUE, token_hash VARCHAR(64) NOT NULL UNIQUE, active BOOLEAN NOT NULL DEFAULT 1, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, rotated_at DATETIME, last_used_at DATETIME)",
            "CREATE TABLE IF NOT EXISTS integration_outbox (seq INTEGER PRIMARY KEY AUTOINCREMENT, event_type VARCHAR(100) NOT NULL, task_type VARCHAR(30) NOT NULL, task_id INTEGER NOT NULL, status VARCHAR(30) NOT NULL, payload_json TEXT NOT NULL DEFAULT '{}', created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)",
            "CREATE INDEX IF NOT EXISTS ix_integration_outbox_created_at ON integration_outbox (created_at)",
            "CREATE TABLE IF NOT EXISTS integration_audit_logs (id INTEGER PRIMARY KEY AUTOINCREMENT, actor VARCHAR(100) NOT NULL, action VARCHAR(100) NOT NULL, target VARCHAR(200) NOT NULL DEFAULT '', status VARCHAR(20) NOT NULL DEFAULT 'success', detail TEXT NOT NULL DEFAULT '', created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)",
        ]:
            try:
                db.session.execute(db.text(sql))
                db.session.commit()
            except Exception:
                db.session.rollback()

        if 'is_local' in server_columns and 'connection_mode' not in server_columns:
            db.session.execute(db.text("UPDATE gitea_servers SET connection_mode=CASE WHEN is_local=1 THEN 'local' ELSE 'ssh' END"))
            db.session.commit()

        try:
            from services.commit_gate_service import (
                DEFAULT_PATTERN,
                DEFAULT_REJECT_MESSAGE,
                OLD_DEFAULT_PATTERN,
                OLD_DEFAULT_REJECT_MESSAGE,
            )
            db.session.execute(
                db.text(
                    """
                    UPDATE commit_message_rules
                    SET pattern = :new_pattern,
                        reject_message = CASE
                            WHEN reject_message = :old_reject OR reject_message = ''
                            THEN :new_reject
                            ELSE reject_message
                        END,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE pattern = :old_pattern
                    """
                ),
                {
                    'new_pattern': DEFAULT_PATTERN,
                    'new_reject': DEFAULT_REJECT_MESSAGE,
                    'old_pattern': OLD_DEFAULT_PATTERN,
                    'old_reject': OLD_DEFAULT_REJECT_MESSAGE,
                },
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

        setting = Setting.query.get('admin_password')
        if not setting:
            User.set_password(INIT_PASSWORD)

        from access.migration import initialize_schema
        initialize_schema()
        from svn_migration.preflights import backfill as backfill_svn_preflights
        backfill_svn_preflights()
        from access.authentication import initialize_access
        initialize_access()

        from services.integration_outbox_service import synchronize_bootstrap_token
        if INTEGRATION_ENABLED and synchronize_bootstrap_token(INTEGRATION_SERVICE_TOKEN):
            db.session.commit()

    from routes.auth_routes import auth_bp
    from routes.server_routes import server_bp
    from routes.backup_routes import backup_bp
    from routes.restore_routes import restore_bp
    from routes.settings_routes import settings_bp
    from routes.schedule_routes import schedule_bp
    from routes.alert_routes import alert_bp
    from routes.dashboard_routes import dashboard_bp
    from routes.mirror_routes import mirror_bp
    from routes.statistics_routes import statistics_bp
    from routes.commit_gate_routes import commit_gate_bp
    from routes.integration_routes import integration_bp
    from routes.policy_routes import policy_bp
    from routes.ai_review_routes import ai_review_bp
    from routes.approval_routes import approval_bp, approval_internal_bp, approval_view_bp

    from routes.access_routes import access_bp
    from access.internal import internal_bp, context_bp
    app.register_blueprint(access_bp, url_prefix='/api/access')
    app.register_blueprint(internal_bp, url_prefix='/api/internal/authorization')
    app.register_blueprint(context_bp, url_prefix='/api/access')
    app.register_blueprint(auth_bp, url_prefix='/api')
    app.register_blueprint(server_bp, url_prefix='/api')
    app.register_blueprint(restore_bp, url_prefix='/api')
    app.register_blueprint(backup_bp, url_prefix='/api')
    app.register_blueprint(settings_bp, url_prefix='/api')
    app.register_blueprint(schedule_bp, url_prefix='/api')
    app.register_blueprint(alert_bp, url_prefix='/api')
    app.register_blueprint(dashboard_bp, url_prefix='/api')
    app.register_blueprint(mirror_bp, url_prefix='/api')
    app.register_blueprint(statistics_bp, url_prefix='/api')
    from routes.engineering_activity_routes import engineering_bp
    app.register_blueprint(engineering_bp, url_prefix='/api/engineering-activity')
    app.register_blueprint(commit_gate_bp, url_prefix='/api')
    app.register_blueprint(integration_bp, url_prefix='/api/integrations/v1')
    app.register_blueprint(policy_bp, url_prefix='/api/repository-policies')
    from routes.ocr_scan_routes import ocr_scan_bp
    app.register_blueprint(ocr_scan_bp, url_prefix="/api/ai-review/ocr")
    app.register_blueprint(ai_review_bp, url_prefix='/api/ai-review')
    app.register_blueprint(approval_bp, url_prefix='/api/approval-rules')
    app.register_blueprint(approval_internal_bp, url_prefix='/api/approval-internal')
    app.register_blueprint(approval_view_bp, url_prefix='/api/approval-view')
    from routes.management_routes import management_bp
    app.register_blueprint(management_bp, url_prefix='/api/management')
    from routes.svn_migration_routes import svn_migration_bp
    app.register_blueprint(svn_migration_bp, url_prefix='/api/svn-migrations')
    from routes.git_migration_routes import git_migration_bp
    app.register_blueprint(git_migration_bp, url_prefix='/api/git-migrations')

    if os.environ.get('AI_REVIEW_HOST_POLICY_FILE'):
        from ai_review.host_policy import ensure
        ensure()

    @app.before_request
    def upgrade_maintenance():
        from services.upgrade_maintenance import active
        if active() and request.path != '/api/session':
            return jsonify(error='正在升级并核对数据，请稍后访问'), 503

    @app.before_request
    def check_host_ip():
        if not request.endpoint:
            return None
        read_only = {'list_servers', 'get_server', 'list_backups', 'list_restore_tasks', 'get_restore_steps', 'get_schedule_logs', 'list_schedules', 'list_alerts', 'alert_summary', 'recent_activity', 'list_mirrors', 'mirror_status', 'overview', 'commit_trend', 'repo_ranking', 'author_ranking', 'author_detail', 'author_repos', 'author_trend', 'delete_info', 'list_rules', 'list_repos', 'test_rule'}
        protected_prefixes = ('servers.', 'backups.', 'restore.', 'schedule.', 'commit_gate.')
        action = request.endpoint.split('.')[-1] if '.' in request.endpoint else ''
        endpoint_val = request.endpoint

        if any(endpoint_val.startswith(p) for p in protected_prefixes) and action not in read_only:
            from models import get_setting
            host_ip = get_setting('host_ip', '')
            if not host_ip:
                return jsonify({'error': '请先在「系统设置」中配置本机IP'}), 400
        return None

    from access.control import install as install_access_control
    install_access_control(app)
    from svn_migration.guards import install as install_svn_guards
    install_svn_guards(app)
    from services.backup_recovery import install_guards as install_backup_recovery_guards
    install_backup_recovery_guards(app)

    from services.scheduler_service import start_scheduler
    if os.environ.get('DISABLE_BACKGROUND_TASKS') != '1':
        start_scheduler(app)
        from services.backup_replica import start as start_backup_replica
        start_backup_replica(app)
        from engineering_activity.worker import start as start_engineering_activity
        start_engineering_activity(app)
        from services.policy_tasks import start_policy_worker
        start_policy_worker(app)
        if os.environ.get('GM_UPGRADE_MAINTENANCE') != '1':
            from services.backup_recovery import start as start_backup_recovery
            start_backup_recovery(app)

    if os.environ.get('GM_UPGRADE_MAINTENANCE') != '1' and os.environ.get('AI_REVIEW_HOST_POLICY_FILE'):
        from ai_review.setup_service import start
        start(app)
        from ai_review.pr_agent_signals import start_monitor
        start_monitor(app)
        from ai_review.native_runs import start as start_native_review_runs
        start_native_review_runs(app)

    return app
