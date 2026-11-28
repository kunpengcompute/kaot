#!/usr/bin/env python3
"""
KAOT WebUI - Flask应用
提供可视化调优界面
"""

import os
import sys
import json
import argparse
import datetime
import time
import hmac
import secrets
from functools import wraps
from flask import Flask, render_template, request, jsonify, redirect, url_for, session, abort

script_dir = os.path.dirname(os.path.abspath(__file__))
base_dir = os.path.dirname(script_dir)
sys.path.insert(0, script_dir)

import i18n
from runner import KAOTRunner
from rate_limit import RateLimiter
from auth import configure_app, verify_token
from audit import audit_event

app = Flask(__name__)
startup_token, token_from_env = configure_app(app)
i18n.init_app(app)

rate_limiter = RateLimiter()
login_limiter = RateLimiter(max_requests=5, window_seconds=60, daily_quota=100000)


def _client_ip():
    if os.environ.get('KAOT_TRUST_PROXY', '0') == '1':
        forwarded = request.headers.get('X-Forwarded-For', '')
        if forwarded:
            return forwarded.split(',')[0].strip()
    return request.remote_addr or 'unknown'


def rate_limited(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        allowed, reason = rate_limiter.allow(_client_ip())
        if not allowed:
            message = '请求过于频繁，请稍后再试' if reason == 'rate' else '每日任务配额已用尽'
            return jsonify({'error': message}), 429
        return func(*args, **kwargs)
    return wrapper


def require_role(role):
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            if session.get('role') != role:
                return jsonify({'error': '权限不足'}), 403
            return func(*args, **kwargs)
        return wrapper
    return decorator


def _current_owner():
    return session.get('user') or 'admin'


def _get_owned_task(task_id):
    task = runner.get_task_info(task_id)
    if not task:
        return None
    if task.get('owner', 'admin') != _current_owner():
        return None
    return task


@app.before_request
def _enforce_auth():
    path = request.path
    if path in ('/login', '/api/health', '/favicon.ico') or path.startswith('/static/'):
        return None
    if not session.get('authenticated'):
        if path.startswith('/api/'):
            return jsonify({'error': '未认证，请先登录'}), 401
        return redirect(url_for('login_page', next=path))
    if request.method in ('POST', 'PUT', 'DELETE', 'PATCH'):
        expected = session.get('csrf_token', '')
        supplied = request.headers.get('X-CSRF-Token') or request.form.get('csrf_token', '')
        if not expected or not supplied or not hmac.compare_digest(str(supplied), str(expected)):
            if path.startswith('/api/'):
                return jsonify({'error': 'CSRF 校验失败'}), 403
            abort(403)
    return None


@app.context_processor
def _inject_auth_context():
    return {
        'csrf_token': session.get('csrf_token', ''),
        'current_user': session.get('user', ''),
        'is_authenticated': bool(session.get('authenticated')),
    }


@app.after_request
def _audit_writes(response):
    if request.method in ('POST', 'PUT', 'DELETE', 'PATCH') and request.path != '/login':
        audit_event(
            f'{request.method} {request.path}',
            user=session.get('user', 'anonymous'),
            ip=_client_ip(),
            target=request.path,
            result=str(response.status_code),
        )
    return response


@app.route('/login', methods=['GET', 'POST'])
def login_page():
    if request.method == 'GET':
        if session.get('authenticated'):
            return redirect(url_for('index'))
        return render_template('login.html', error=None, next=request.args.get('next', '/'))

    allowed, _ = login_limiter.allow(_client_ip(), count_as_task=False)
    if not allowed:
        audit_event('login_rate_limited', ip=_client_ip(), result='denied')
        return render_template('login.html', error='尝试过于频繁，请稍后再试',
                               next=request.form.get('next', '/')), 429

    token = request.form.get('token', '').strip()
    if verify_token(token, app.config.get('AUTH_TOKEN_HASH', '')):
        session.clear()
        session['authenticated'] = True
        session['user'] = 'admin'
        session['role'] = 'admin'
        session['csrf_token'] = secrets.token_urlsafe(32)
        audit_event('login_success', user='admin', ip=_client_ip())
        next_url = request.form.get('next') or request.args.get('next') or '/'
        if not next_url.startswith('/') or next_url.startswith('//'):
            next_url = '/'
        return redirect(next_url)

    audit_event('login_failed', ip=_client_ip(), result='denied')
    return render_template('login.html', error='Token 不正确',
                           next=request.form.get('next', '/')), 401


@app.route('/logout')
def logout():
    user = session.get('user', 'anonymous')
    session.clear()
    audit_event('logout', user=user, ip=_client_ip())
    return redirect(url_for('login_page'))


@app.template_filter('datetime')
def format_datetime(timestamp):
    if not timestamp:
        return '-'
    dt = datetime.datetime.fromtimestamp(timestamp)
    return dt.strftime('%Y-%m-%d %H:%M:%S')


@app.template_filter('duration')
def format_duration(seconds):
    if not seconds:
        return '-'
    if seconds < 60:
        return f"{seconds:.1f}s"
    minutes = int(seconds / 60)
    secs = seconds % 60
    return f"{minutes}m {secs:.0f}s"


config_path = os.path.join(script_dir, 'webui_config.yaml')
runner = KAOTRunner(config_path, base_dir=base_dir)


def _internal_error(context):
    """记录完整异常到服务端日志，对外仅返回通用错误，避免泄露路径/Errno 等信息。"""
    app.logger.exception('KAOT WebUI %s failed', context)
    return jsonify({'error': '服务器内部错误，请查看服务端日志'}), 500


@app.route('/')
def index():
    scenarios = runner.get_scenarios()
    return render_template('index.html', scenarios=scenarios)


@app.route('/scenario/<name>')
def scenario_page(name):
    scenario_info = runner.get_scenario_info(name)
    if not scenario_info:
        return render_template('error.html', message=i18n.gettext('errors.scenario_not_found')), 404
    
    features = runner.get_features(name)
    return render_template('scenario.html', scenario=scenario_info, features=features)


@app.route('/feature/<scenario>/<feature_name>')
def feature_page(scenario, feature_name):
    feature_info = runner.get_feature_info(scenario, feature_name)
    if not feature_info:
        return render_template('error.html', message=i18n.gettext('errors.feature_not_found')), 404
    
    scenario_info = runner.get_scenario_info(scenario)
    return render_template('feature.html', feature=feature_info, scenario=scenario_info)


@app.route('/library')
def library_page():
    libraries = runner.get_libraries()
    return render_template('library.html', libraries=libraries)


@app.route('/library/<name>')
def library_detail_page(name):
    library_info = runner.get_library_info(name)
    if not library_info:
        return render_template('error.html', message=i18n.gettext('errors.library_not_found')), 404
    return render_template('library_detail.html', library=library_info)


@app.route('/tasks')
def tasks_page():
    tasks = [t for t in runner.get_all_tasks()
             if t.get('owner', 'admin') == _current_owner()]
    return render_template('tasks.html', tasks=tasks, now=time.time())


@app.route('/logs/<task_id>')
def logs_page(task_id):
    task = _get_owned_task(task_id)
    if not task:
        return render_template('error.html', message=i18n.gettext('errors.task_not_found')), 404
    return render_template('logs.html', task=task)


@app.route('/config')
def config_page():
    files = runner.get_config_files()
    return render_template('config.html', files=files)


@app.route('/config/<filename>')
def config_detail_page(filename):
    content = runner.get_config_content(filename)
    if content is None:
        return render_template('error.html', message=i18n.gettext('errors.config_not_found')), 404
    return render_template('config_detail.html', filename=filename, content=content)


@app.route('/lang/<locale>')
def switch_language(locale):
    target = i18n.safe_redirect_target(request.args.get('next')) or url_for('index')
    response = redirect(target)
    if locale in i18n.LANGUAGES:
        response.set_cookie(i18n.LANG_COOKIE, locale, max_age=i18n.LANG_COOKIE_MAX_AGE,
                            samesite='Lax', httponly=True)
    return response


@app.errorhandler(404)
def page_not_found(error):
    message = i18n.gettext('errors.page_not_found')
    if request.path.startswith('/api/'):
        return jsonify({'error': message}), 404
    return render_template('error.html', message=message), 404


@app.route('/api/scenarios')
def api_scenarios():
    return jsonify(runner.get_scenarios())


@app.route('/api/scenario/<name>')
def api_scenario(name):
    info = runner.get_scenario_info(name)
    if not info:
        return jsonify({'error': i18n.gettext('errors.scenario_not_found')}), 404
    return jsonify(info)


@app.route('/api/features/<scenario>')
def api_features(scenario):
    return jsonify(runner.get_features(scenario))


@app.route('/api/feature/<scenario>/<feature_name>')
def api_feature(scenario, feature_name):
    info = runner.get_feature_info(scenario, feature_name)
    if not info:
        return jsonify({'error': i18n.gettext('errors.feature_not_found')}), 404
    return jsonify(info)


@app.route('/api/generate', methods=['POST'])
@rate_limited
def api_generate():
    data = request.json
    scenario = data.get('scenario')
    features = data.get('features', [])
    output_file = data.get('output_file', 'feature_config.yaml')
    configfile = data.get('configfile')
    
    if not scenario and not features:
        return jsonify({'error': i18n.gettext('errors.missing_scenario_or_features')}), 400
    
    try:
        result = runner.generate_config_async(scenario, features, output_file, configfile)
        if result.get('status') == 'busy':
            return jsonify(result), 429
        return jsonify(result)
    except Exception:
        return _internal_error('generate')


@app.route('/api/execute', methods=['POST'])
@rate_limited
def api_execute():
    data = request.json
    target_file = data.get('target_file')
    features = data.get('features', [])
    configfile = data.get('configfile')
    
    if not target_file:
        return jsonify({'error': i18n.gettext('errors.missing_param', param='target_file')}), 400
    
    try:
        result = runner.execute_config_async(target_file, features, configfile)
        if result.get('status') == 'busy':
            return jsonify(result), 429
        return jsonify(result)
    except Exception:
        return _internal_error('execute')


@app.route('/api/basecfg', methods=['POST'])
@rate_limited
def api_basecfg():
    data = request.json or {}
    configfile = data.get('configfile')
    
    try:
        result = runner.generate_basecfg_async(configfile)
        if result.get('status') == 'busy':
            return jsonify(result), 429
        return jsonify(result)
    except Exception:
        return _internal_error('basecfg')


@app.route('/api/install', methods=['POST'])
@rate_limited
@require_role('admin')
def api_install():
    data = request.json
    library = data.get('library')
    install_dir = data.get('install_dir')
    
    if not library:
        return jsonify({'error': i18n.gettext('errors.missing_param', param='library')}), 400
    
    try:
        result = runner.install_library_async(library, install_dir)
        if result.get('status') == 'busy':
            return jsonify(result), 429
        return jsonify(result)
    except Exception:
        return _internal_error('install')


@app.route('/api/uninstall', methods=['POST'])
@rate_limited
@require_role('admin')
def api_uninstall():
    data = request.json
    library = data.get('library')
    
    if not library:
        return jsonify({'error': i18n.gettext('errors.missing_param', param='library')}), 400
    
    try:
        result = runner.uninstall_library_async(library)
        if result.get('status') == 'busy':
            return jsonify(result), 429
        return jsonify(result)
    except Exception:
        return _internal_error('uninstall')


@app.route('/api/logs/<task_id>')
def api_logs(task_id):
    if not _get_owned_task(task_id):
        return jsonify({'error': '任务不存在'}), 404
    try:
        last_pos = int(request.args.get('pos', 0))
    except (TypeError, ValueError):
        last_pos = 0
    if last_pos < 0:
        last_pos = 0
    result = runner.get_log_content(task_id, last_pos)
    return jsonify(result)


@app.route('/api/task/<task_id>')
def api_task(task_id):
    task = _get_owned_task(task_id)
    if not task:
        return jsonify({'error': i18n.gettext('errors.task_not_found')}), 404
    return jsonify(task)


@app.route('/api/tasks')
def api_tasks():
    tasks = [t for t in runner.get_all_tasks()
             if t.get('owner', 'admin') == _current_owner()]
    return jsonify(tasks)


@app.route('/api/kill/<task_id>', methods=['POST'])
def api_kill(task_id):
    if not _get_owned_task(task_id):
        return jsonify({'error': '任务不存在'}), 404
    result = runner.kill_task(task_id)
    if result.get('success'):
        return jsonify(result)
    if result.get('conflict'):
        return jsonify(result), 409
    return jsonify(result), 400


@app.route('/api/retry/<task_id>', methods=['POST'])
@rate_limited
def api_retry(task_id):
    if not _get_owned_task(task_id):
        return jsonify({'error': '任务不存在'}), 404
    result = runner.retry_task(task_id)
    if result.get('status') == 'busy':
        return jsonify(result), 429
    if result.get('task_id'):
        return jsonify(result)
    if result.get('conflict'):
        return jsonify(result), 409
    return jsonify(result), 400


@app.route('/api/task/<task_id>/config')
def api_task_config(task_id):
    task = _get_owned_task(task_id)
    if not task:
        return jsonify({'error': i18n.gettext('errors.task_not_found')}), 404
    
    params = task.get('params', {})
    output_file = params.get('output_file') or params.get('target_file')
    
    if not output_file:
        return jsonify({'error': i18n.gettext('errors.task_no_config')}), 404
    
    content = runner.get_config_content(output_file)
    if content is None:
        return jsonify({'error': i18n.gettext('errors.config_not_found')}), 404
    
    return jsonify({'filename': output_file, 'content': content})


@app.route('/api/task/<task_id>/dbconfig')
def api_task_dbconfig(task_id):
    task = _get_owned_task(task_id)
    if not task:
        return jsonify({'error': i18n.gettext('errors.task_not_found')}), 404
    
    params = task.get('params', {})
    configfile = params.get('configfile')
    
    if not configfile:
        if task.get('type') == 'execute':
            yaml_file = params.get('target_file')
            if yaml_file:
                configfile = runner.get_configfile_from_yaml(yaml_file)
        
        if not configfile:
            return jsonify({'error': i18n.gettext('errors.task_no_dbconfig')}), 404
    
    content = runner.get_database_config_content(configfile)
    if content is None:
        return jsonify({'error': i18n.gettext('errors.dbconfig_unreadable')}), 404
    
    if ':' in configfile:
        _, file_path = configfile.split(':', 1)
    else:
        file_path = configfile
    
    audit_event('read_db_config', user=_current_owner(), ip=_client_ip(),
                target=file_path, result='success')
    return jsonify({'filename': file_path, 'configfile': configfile, 'content': content})


@app.route('/api/config/files')
def api_config_files():
    return jsonify(runner.get_config_files())


@app.route('/api/config/<filename>')
def api_config_content(filename):
    content = runner.get_config_content(filename)
    if content is None:
        audit_event('read_config', user=_current_owner(), ip=_client_ip(),
                    target=filename, result='not_found')
        return jsonify({'error': i18n.gettext('errors.file_not_found')}), 404
    audit_event('read_config', user=_current_owner(), ip=_client_ip(),
                target=filename, result='success')
    return jsonify({'filename': filename, 'content': content})


@app.route('/api/config/<filename>', methods=['PUT'])
@require_role('admin')
def api_config_save(filename):
    data = request.json
    content = data.get('content', '')
    result = runner.save_config_content(filename, content)
    if result.get('success'):
        return jsonify(result)
    else:
        return jsonify(result), 400


@app.route('/api/config/<filename>', methods=['DELETE'])
@require_role('admin')
def api_config_delete(filename):
    result = runner.delete_config_file(filename)
    if result.get('success'):
        return jsonify(result)
    else:
        return jsonify(result), 400


@app.route('/api/libraries')
def api_libraries():
    return jsonify(runner.get_libraries())


@app.route('/api/library/<name>')
def api_library(name):
    info = runner.get_library_info(name)
    if not info:
        return jsonify({'error': i18n.gettext('errors.library_not_found')}), 404
    return jsonify(info)


@app.route('/api/health')
def api_health():
    # 仅返回存活状态，避免匿名泄露安装路径与配置修改时间
    return jsonify({'status': 'ok'})


def main():
    parser = argparse.ArgumentParser(description='KAOT WebUI')
    parser.add_argument('--port', type=int, default=8080, help='服务端口')
    parser.add_argument('--host', default='127.0.0.1', help='绑定地址')
    parser.add_argument('--debug', action='store_true', help='调试模式')
    args = parser.parse_args()
    
    # Werkzeug 调试器会绕过路由认证，禁止在非回环地址上启用
    if args.debug and args.host not in ('127.0.0.1', 'localhost', '::1'):
        print("警告: 调试模式禁止绑定非回环地址，已强制绑定 127.0.0.1")
        args.host = '127.0.0.1'
    
    if token_from_env:
        print("登录 Token: 使用环境变量 KAOT_WEBUI_TOKEN（不打印原文）")
    else:
        print("=== WebUI 登录 Token（仅本次启动有效） ===")
        print(startup_token)
        print("请打开 /login 并粘贴该 Token；重启 WebUI 后会重新生成。")
    if args.host == '0.0.0.0':
        print("警告: 当前绑定 0.0.0.0，Token 将经明文 HTTP 传输；"
              "建议仅绑 127.0.0.1 并通过 SSH 隧道访问，或在前置反向代理启用 TLS。")
    print()
    print(f"=== KAOT WebUI ===")
    print(f"启动端口: {args.port}")
    print(f"访问地址: http://{args.host if args.host != '0.0.0.0' else '本机IP'}:{args.port}")
    print(f"配置文件: {config_path}")
    print(f"基准目录: {base_dir}")
    print()
    
    app.run(host=args.host, port=args.port, debug=args.debug, threaded=True)


if __name__ == '__main__':
    main()
