#!/usr/bin/env python3
"""
KAOT Runner - WebUI执行引擎
负责解析配置、构建命令、执行调优、管理日志
"""

import os
import re
import sys
import yaml
import json
import time
import signal
import atexit
import datetime
import subprocess
import threading
import glob
import copy
import tempfile
from typing import Dict, List, Optional, Any
from pathlib import Path

script_dir = os.path.dirname(os.path.abspath(__file__))
project_root = os.path.dirname(script_dir)
sys.path.insert(0, project_root)

from i18n import gettext, localize

# 数据库配置读取策略：默认只允许常见数据库安装根目录与配置文件名。
# 可通过 webui_config.yaml 的 db_config_allowed_roots / db_config_allowed_names，
# 或环境变量 KAOT_DB_CONFIG_ROOTS（os.pathsep 分隔）/ KAOT_DB_CONFIG_NAMES（逗号分隔）追加。
_DEFAULT_DB_CONFIG_ROOTS = (
    "/opt/Kingbase",
    "/opt/software/opengauss",
    "/opt/huawei/install",
    "/opt/openGauss",
    "/opt/dmdbms",
    "/home/openGauss",
    "/home/opengauss",
    "/home/dmdba",
    "/var/lib/pgsql",
    "/var/lib/opengauss",
    "/var/lib/kingbase",
    "/var/lib/dm",
)
_DEFAULT_DB_CONFIG_NAMES = {
    "kingbase.conf",
    "opengauss.conf",
    "postgresql.conf",
    "dm.ini",
}
_SECRET_KEY_PATTERN = re.compile(
    r"(?i)(pass(word|wd)?|pwd|secret|token|credential|private[_-]?key|ssl[_-]?key)"
)
_DSN_CREDENTIAL_RE = re.compile(
    r"(?i)(\b[a-z][a-z0-9+.-]*://[^:/\s]+:)([^/\s]+)(@)"
)


class KAOTRunner:
    """KAOT WebUI执行引擎"""
    
    def __init__(self, config_path: str, base_dir: str = None):
        self.config_path = config_path
        self.base_dir = base_dir or os.path.dirname(config_path)
        self.config = self._load_config()
        self.log_chunk_chars = self._env_int("KAOT_WEBUI_LOG_CHUNK_CHARS", 262144, 1024, 4 * 1024 * 1024)
        self.task_ttl_hours = self._env_int("KAOT_WEBUI_TASK_TTL_HOURS", 24, 1, 720)
        self.max_tasks = self._env_int("KAOT_WEBUI_MAX_TASKS", 200, 10, 10000)
        self.max_concurrent_tasks = self._env_int("KAOT_MAX_CONCURRENT_TASKS", 2, 1, 100)
        self.max_retries = self._env_int("KAOT_MAX_RETRIES", 3, 0, 100)
        self.retry_cooldown_seconds = self._env_int("KAOT_RETRY_COOLDOWN_SECONDS", 30, 0, 3600)
        self._task_semaphore = threading.BoundedSemaphore(self.max_concurrent_tasks)
        self._active_feature_keys = set()
        self.log_level = self._resolve_log_level()
        self.db_config_roots = self._load_db_config_roots()
        self.db_config_names = self._load_db_config_names()
        self.db_config_max_bytes = self._env_int(
            "KAOT_DB_CONFIG_MAX_BYTES", 2 * 1024 * 1024, 1024, 16 * 1024 * 1024
        )
        self.kill_grace_seconds = self._env_int("KAOT_KILL_GRACE_SECONDS", 30, 1, 300)
        self.running_tasks: Dict[str, Dict] = {}
        self.task_counter = 0
        self._lock = threading.Lock()
        self._cleaning_up = False
        
        self.logs_dir = os.path.join(self.base_dir, "webui/logs")
        self.output_dir = os.path.join(self.base_dir, "output")
        os.makedirs(self.logs_dir, exist_ok=True)
        os.makedirs(self.output_dir, exist_ok=True)
        
        self._recover_tasks_on_startup()
        atexit.register(self._cleanup_on_exit)
        signal.signal(signal.SIGTERM, self._signal_handler)
        signal.signal(signal.SIGINT, self._signal_handler)
    
    def _load_config(self) -> Dict:
        with open(self.config_path, 'r', encoding='utf-8') as f:
            return yaml.safe_load(f)

    @staticmethod
    def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
        """读取整型环境变量，非法或越界时回退默认值。"""
        try:
            value = int(os.environ.get(name, default))
        except (TypeError, ValueError):
            return default
        if value < minimum or value > maximum:
            return default
        return value

    def _load_db_config_roots(self) -> List[str]:
        roots = list(_DEFAULT_DB_CONFIG_ROOTS)
        if isinstance(self.config, dict):
            cfg_roots = self.config.get("db_config_allowed_roots")
            if isinstance(cfg_roots, list):
                roots.extend(str(item) for item in cfg_roots if item)
        env_roots = os.environ.get("KAOT_DB_CONFIG_ROOTS", "")
        roots.extend(item for item in env_roots.split(os.pathsep) if item)
        normalized = []
        for root in roots:
            real_root = os.path.realpath(os.path.expanduser(str(root)))
            if real_root not in normalized:
                normalized.append(real_root)
        return normalized

    def _load_db_config_names(self) -> set:
        names = set(_DEFAULT_DB_CONFIG_NAMES)
        if isinstance(self.config, dict):
            cfg_names = self.config.get("db_config_allowed_names")
            if isinstance(cfg_names, list):
                names.update(str(item).lower() for item in cfg_names if item)
        env_names = os.environ.get("KAOT_DB_CONFIG_NAMES", "")
        names.update(item.strip().lower() for item in env_names.split(",") if item.strip())
        return names

    def _resolve_log_level(self) -> str:
        """默认使用 info 级别，避免 DEBUG 日志泄露主机环境信息；排障时可显式开启。"""
        level = os.environ.get("KAOT_WEBUI_LOG_LEVEL", "info").lower()
        if level not in ("debug", "info", "warning", "error", "critical"):
            return "info"
        return level
    
    @staticmethod
    def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
        """读取整型环境变量，非法或越界时回退默认值。"""
        try:
            value = int(os.environ.get(name, default))
        except (TypeError, ValueError):
            return default
        if value < minimum or value > maximum:
            return default
        return value
    
    def get_scenarios(self, locale: Optional[str] = None) -> List[Dict]:
        scenarios = []
        for name, data in self.config.get('scenarios', {}).items():
            scenarios.append({
                'name': name,
                'display_name': localize(data, 'display_name', locale, name),
                'description': localize(data, 'description', locale),
                'icon': data.get('icon', 'server'),
                'feature_count': len(data.get('features', [])),
                'requires_configfile': data.get('requires_configfile', False),
                'configfile_hint': localize(data, 'configfile_hint', locale),
                'configfile_example': data.get('configfile_example', '')
            })
        return scenarios
    
    def get_scenario_info(self, scenario_name: str, locale: Optional[str] = None) -> Optional[Dict]:
        scenario = self.config.get('scenarios', {}).get(scenario_name)
        if not scenario:
            return None
        return {
            'name': scenario_name,
            'display_name': localize(scenario, 'display_name', locale, scenario_name),
            'description': localize(scenario, 'description', locale),
            'icon': scenario.get('icon', 'server'),
            'requires_configfile': scenario.get('requires_configfile', False),
            'configfile_hint': localize(scenario, 'configfile_hint', locale),
            'configfile_example': scenario.get('configfile_example', '')
        }
    
    def get_features(self, scenario_name: str, locale: Optional[str] = None) -> List[Dict]:
        scenario = self.config.get('scenarios', {}).get(scenario_name)
        if not scenario:
            return []
        
        features = []
        for feat in scenario.get('features', []):
            features.append({
                'name': feat.get('name'),
                'title': localize(feat, 'title', locale, feat.get('name')),
                'description': localize(feat, 'description', locale),
                'needs_reboot': feat.get('needs_reboot', False),
                'has_params': len(feat.get('params', [])) > 0
            })
        return features
    
    def get_feature_info(self, scenario_name: str, feature_name: str,
                         locale: Optional[str] = None) -> Optional[Dict]:
        scenario = self.config.get('scenarios', {}).get(scenario_name)
        if not scenario:
            return None
        
        for feat in scenario.get('features', []):
            if feat.get('name') == feature_name:
                params_info = []
                
                for param in feat.get('params', []):
                    param_info = {
                        'name': param.get('name'),
                        'type': param.get('type', 'text'),
                        'label': localize(param, 'label', locale, param.get('name')),
                        'required': param.get('required', False),
                        'default': param.get('default', ''),
                        'placeholder': localize(param, 'placeholder', locale),
                        'description': localize(param, 'description', locale)
                    }
                    if param.get('type') == 'select':
                        param_info['options'] = param.get('options', [])
                    if param.get('type') == 'number':
                        param_info['min'] = param.get('min')
                        param_info['max'] = param.get('max')
                    params_info.append(param_info)
                
                return {
                    'name': feature_name,
                    'title': localize(feat, 'title', locale, feature_name),
                    'description': localize(feat, 'description', locale),
                    'needs_reboot': feat.get('needs_reboot', False),
                    'params': params_info,
                    'scenario': scenario_name
                }
        return None
    
    def _validate_db_config_path(self, file_path: str) -> Optional[str]:
        """校验数据库配置文件路径：普通文件、受控根目录、白名单文件名与大小上限。"""
        if not isinstance(file_path, str) or not file_path.strip():
            return None
        real_path = os.path.realpath(os.path.expanduser(file_path))
        # realpath 已解析软链接；必须仍是普通文件，且解析后的文件名也在白名单内，防软链接指向敏感文件
        if not os.path.isfile(real_path):
            return None
        if os.path.basename(real_path).lower() not in self.db_config_names:
            return None
        for root in self.db_config_roots:
            if root in ("", "/") or not os.path.isdir(root):
                continue
            try:
                if os.path.commonpath([real_path, root]) == root:
                    break
            except ValueError:
                continue
        else:
            return None
        try:
            if os.path.getsize(real_path) > self.db_config_max_bytes:
                return None
        except OSError:
            return None
        return real_path

    @staticmethod
    def _mask_db_config_secrets(content: str) -> str:
        """对数据库配置中的口令/密钥类键值与连接串凭据做服务端掩码。"""
        masked_lines = []
        for line in content.splitlines(keepends=True):
            body = line.rstrip("\r\n")
            ending = line[len(body):]
            match = re.match(r"^(\s*)([A-Za-z0-9_.-]+)(\s*[=:]\s*)(.*)$", body)
            if match and _SECRET_KEY_PATTERN.search(match.group(2)):
                body = f"{match.group(1)}{match.group(2)}{match.group(3)}***"
            masked_lines.append(body + ending)
        content = "".join(masked_lines)
        return _DSN_CREDENTIAL_RE.sub(r"\1***\3", content)

    def get_database_config_content(self, configfile: str) -> Optional[str]:
        if not configfile:
            return None
        
        if ':' in configfile:
            _, file_path = configfile.split(':', 1)
        else:
            file_path = configfile
        
        full_path = self._validate_db_config_path(file_path)
        if not full_path:
            return None
        
        try:
            with open(full_path, 'r', encoding='utf-8') as f:
                content = f.read(self.db_config_max_bytes + 1)
            if len(content) > self.db_config_max_bytes:
                return None
            return self._mask_db_config_secrets(content)
        except Exception as e:
            print(f"读取数据库配置文件失败: {e}")
            return None
    
    def get_configfile_from_yaml(self, yaml_file: str) -> Optional[str]:
        try:
            full_path = self._resolve_output_path(yaml_file)
        except ValueError:
            return None
        if not os.path.exists(full_path):
            return None
        
        try:
            with open(full_path, 'r', encoding='utf-8') as f:
                content = yaml.safe_load(f)
            
            if not content:
                return None
            
            optimization_items = content.get('OPTIMIZATION_ITEMS', [])
            if not isinstance(optimization_items, list):
                return None
            for item in optimization_items:
                if not isinstance(item, dict):
                    continue
                config_path = item.get('config_path')
                config_mapping_apps_name = item.get('config_mapping_apps_name')
                if config_path and config_mapping_apps_name:
                    return f"{config_mapping_apps_name}:{config_path}"
                elif config_path:
                    return config_path
            
            return None
        except Exception as e:
            print(f"从配置文件提取数据库路径失败: {e}")
            return None
    
    def get_libraries(self, locale: Optional[str] = None) -> List[Dict]:
        libraries = []
        for name, data in self.config.get('libraries', {}).items():
            libraries.append({
                'name': name,
                'display_name': localize(data, 'display_name', locale, name),
                'description': localize(data, 'description', locale),
                'manual_download': data.get('manual_download', False),
                'download_url': data.get('download_url', '')
            })
        return libraries
    
    def get_library_info(self, library_name: str, locale: Optional[str] = None) -> Optional[Dict]:
        lib = self.config.get('libraries', {}).get(library_name)
        if not lib:
            return None
        
        params_info = []
        for param in lib.get('params', []):
            param_info = {
                'name': param.get('name'),
                'type': param.get('type', 'text'),
                'label': localize(param, 'label', locale, param.get('name')),
                'required': param.get('required', False),
                'default': param.get('default', ''),
                'placeholder': localize(param, 'placeholder', locale),
                'description': localize(param, 'description', locale)
            }
            params_info.append(param_info)
        
        return {
            'name': library_name,
            'display_name': localize(lib, 'display_name', locale, library_name),
            'description': localize(lib, 'description', locale),
            'manual_download': lib.get('manual_download', False),
            'download_url': lib.get('download_url', ''),
            'params': params_info
        }
    
    def generate_task_id(self) -> str:
        with self._lock:
            self.task_counter += 1
            return f"task_{int(time.time())}_{self.task_counter}"
    
    def build_generate_command(self, scenario: str, features: List[str], 
                                output_file: str, configfile: str = None) -> List[str]:
        cmd = ['python3', os.path.join(self.base_dir, 'kaot.py'), 'generate']
        
        if features:
            cmd.extend(['-f', ','.join(features)])
        elif scenario:
            cmd.extend(['-s', scenario])
        
        cmd.extend(['-o', output_file])
        
        if configfile:
            cmd.extend(['--configfile', configfile])
        
        cmd.extend(['-l', self.log_level])
        return cmd
    
    def build_execute_command(self, target_file: str, features: List[str] = None,
                               configfile: str = None) -> List[str]:
        cmd = ['python3', os.path.join(self.base_dir, 'kaot.py'), 'execute']
        cmd.extend(['-tp', target_file])
        
        if features:
            cmd.extend(['-f', ','.join(features)])
        
        if configfile:
            cmd.extend(['--configfile', configfile])
        
        cmd.extend(['-l', self.log_level])
        return cmd
    
    def build_install_command(self, library_name: str, install_dir: str = None) -> List[str]:
        cmd = ['python3', os.path.join(self.base_dir, 'kaot.py'), 'install']
        cmd.extend(['-n', library_name])
        
        if install_dir:
            cmd.extend(['-d', install_dir])
        
        cmd.extend(['-l', self.log_level])
        return cmd
    
    def build_uninstall_command(self, library_name: str) -> List[str]:
        cmd = ['python3', os.path.join(self.base_dir, 'kaot.py'), 'uninstall']
        cmd.extend(['-n', library_name])
        cmd.extend(['-l', self.log_level])
        return cmd
    
    def build_basecfg_command(self, configfile: str = None) -> List[str]:
        cmd = ['python3', os.path.join(self.base_dir, 'kaot.py'), 'basecfg']
        if configfile:
            cmd.extend(['--configfile', configfile])
        cmd.extend(['-l', self.log_level])
        return cmd
    
    def _load_target_feature_names(self, target_file) -> List[str]:
        """从 output 内的 target YAML 读取调优项名称；非法路径返回空列表。"""
        if not isinstance(target_file, str) or not target_file:
            return []
        name = os.path.basename(target_file)
        if name != target_file or not name.lower().endswith((".yaml", ".yml")):
            return []
        output_root = os.path.realpath(self.output_dir)
        full_path = os.path.realpath(os.path.join(output_root, name))
        try:
            if os.path.commonpath([full_path, output_root]) != output_root:
                return []
        except ValueError:
            return []
        if not os.path.isfile(full_path):
            return []
        try:
            with open(full_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f)
        except Exception:
            return []
        items = data.get("OPTIMIZATION_ITEMS", []) if isinstance(data, dict) else []
        if not isinstance(items, list):
            return []
        names = []
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                names.append(item["name"])
        return names

    def _task_feature_keys(self, task_type: str, params: Dict = None) -> List[str]:
        """生成任务占用的调优项 key，用于并发互斥。"""
        params = params or {}
        if task_type == "execute":
            features = params.get("features") or []
            if isinstance(features, list) and features:
                return [f"feature:{f}" for f in features]
            names = self._load_target_feature_names(params.get("target_file"))
            if names:
                return [f"feature:{n}" for n in names]
            target = params.get("target_file") or "unknown"
            return [f"target:{os.path.basename(str(target))}"]
        if task_type == "generate":
            features = params.get("features") or []
            if isinstance(features, list) and features:
                return [f"feature:{f}" for f in features]
            if params.get("scenario"):
                return [f"scenario:{params['scenario']}"]
            return [f"generate:{params.get('output_file') or 'default'}"]
        if task_type in ("install", "uninstall"):
            return [f"{task_type}:{params.get('library') or ''}"]
        if task_type == "basecfg":
            return ["basecfg"]
        return [f"{task_type}:default"]

    def execute_async(self, task_type: str, cmd: List[str], 
                      params: Dict = None) -> Dict:
        feature_keys = self._task_feature_keys(task_type, params)
        if not self._task_semaphore.acquire(blocking=False):
            return {'status': 'busy', 'error': f'并发任务已达上限 {self.max_concurrent_tasks}'}
        with self._lock:
            conflicts = set(feature_keys) & self._active_feature_keys
            if conflicts:
                self._task_semaphore.release()
                return {
                    'status': 'busy',
                    'error': f'调优项正在执行: {", ".join(sorted(conflicts))}',
                }
            self._active_feature_keys.update(feature_keys)
        
        task_id = self.generate_task_id()
        log_file = os.path.join(self.logs_dir, f"{task_id}.log")
        
        task_info = {
            'task_id': task_id,
            'type': task_type,
            'status': 'running',
            'start_time': time.time(),
            'log_file': log_file,
            'command': ' '.join(cmd),
            'pid': None,
            'owner': 'admin',
            'feature_keys': feature_keys,
            'params': params or {}
        }
        
        def run_process():
            try:
                with open(log_file, 'w', encoding='utf-8') as f:
                    f.write(f"=== 任务开始: {task_id} ===\n")
                    f.write(f"类型: {task_type}\n")
                    f.write(f"命令: {' '.join(cmd)}\n")
                    f.write("=" * 50 + "\n\n")
                    f.flush()
                    
                    proc = subprocess.Popen(
                        cmd,
                        stdout=f,
                        stderr=subprocess.STDOUT,
                        stdin=subprocess.PIPE,
                        bufsize=0,
                        cwd=self.base_dir,
                        start_new_session=True
                    )
                    
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass
                    
                    with self._lock:
                        task_info['pid'] = proc.pid
                    
                    self._save_task_status(task_id, task_info)
                    
                    proc.wait()
                    
                    with self._lock:
                        task_info['returncode'] = proc.returncode
                        if task_info.get('cancel_requested'):
                            # 进程在收到中止前已成功完成时保留 success，避免把已完成任务改判为 interrupted
                            if proc.returncode == 0:
                                task_info['status'] = 'success'
                            else:
                                task_info['status'] = 'interrupted'
                        else:
                            task_info['status'] = 'success' if proc.returncode == 0 else 'failed'
                        task_info['end_time'] = time.time()
                    
                    self._save_task_status(task_id, task_info)
                    
                    with open(log_file, 'a', encoding='utf-8') as f_append:
                        f_append.write("\n" + "=" * 50 + "\n")
                        f_append.write(f"=== 任务结束: {task_id} ===\n")
                        f_append.write(f"状态: {task_info['status']}\n")
                        f_append.write(f"返回码: {proc.returncode}\n")
                        f_append.write(f"耗时: {task_info['end_time'] - task_info['start_time']:.2f}s\n")
            
            except Exception as e:
                with self._lock:
                    task_info['status'] = 'killed' if task_info.get('cancel_requested') else 'error'
                    task_info['error'] = str(e)
                    task_info['end_time'] = time.time()
                
                self._save_task_status(task_id, task_info)
                
                with open(log_file, 'a', encoding='utf-8') as f:
                    f.write(f"\n错误: {e}\n")
            finally:
                with self._lock:
                    self._active_feature_keys.difference_update(feature_keys)
                try:
                    self._task_semaphore.release()
                except ValueError:
                    pass
        
        thread = threading.Thread(target=run_process, daemon=True)
        try:
            thread.start()
        except Exception:
            with self._lock:
                self._active_feature_keys.difference_update(feature_keys)
            try:
                self._task_semaphore.release()
            except ValueError:
                pass
            raise
        
        # 新增任务前裁剪过期/超量任务，避免注册表随运行时间单调增长
        self._prune_tasks()
        
        with self._lock:
            self.running_tasks[task_id] = task_info
        
        return {
            'task_id': task_id,
            'status': 'started',
            'message': gettext('messages.task_started', task_id=task_id)
        }
    
    def generate_config_async(self, scenario: str, features: List[str], 
                               output_file: str, configfile: str = None) -> Dict:
        cmd = self.build_generate_command(scenario, features, output_file, configfile)
        return self.execute_async('generate', cmd, {
            'scenario': scenario,
            'features': features,
            'output_file': output_file,
            'configfile': configfile
        })
    
    def execute_config_async(self, target_file: str, features: List[str] = None,
                              configfile: str = None) -> Dict:
        cmd = self.build_execute_command(target_file, features, configfile)
        return self.execute_async('execute', cmd, {
            'target_file': target_file,
            'features': features,
            'configfile': configfile
        })
    
    def install_library_async(self, library_name: str, install_dir: str = None) -> Dict:
        cmd = self.build_install_command(library_name, install_dir)
        return self.execute_async('install', cmd, {
            'library': library_name,
            'install_dir': install_dir
        })
    
    def uninstall_library_async(self, library_name: str) -> Dict:
        cmd = self.build_uninstall_command(library_name)
        return self.execute_async('uninstall', cmd, {
            'library': library_name
        })
    
    def generate_basecfg_async(self, configfile: str = None) -> Dict:
        cmd = self.build_basecfg_command(configfile)
        return self.execute_async('basecfg', cmd, {
            'configfile': configfile
        })
    
    def get_task_info(self, task_id: str) -> Optional[Dict]:
        with self._lock:
            task = self.running_tasks.get(task_id)
            if task is not None:
                return copy.deepcopy(task)
        # 内存注册表可能已裁剪过期任务，按需从磁盘状态文件回读，保证已知 task_id 仍可访问
        return self._load_task_status(task_id)
    
    def get_log_content(self, task_id: str, last_pos: int = 0, max_chars: int = None) -> Dict:
        task = self.get_task_info(task_id)
        if not task:
            return {'content': '', 'pos': 0, 'status': 'unknown', 'truncated': False}
        
        status = task.get('status') if isinstance(task.get('status'), str) else 'unknown'
        log_file = task.get('log_file')
        if not isinstance(log_file, str) or not log_file or not os.path.exists(log_file):
            return {'content': '', 'pos': 0, 'status': status, 'truncated': False}
        
        try:
            start = int(last_pos)
        except (TypeError, ValueError):
            start = 0
        if start < 0:
            start = 0
        
        try:
            limit = int(max_chars) if max_chars is not None else self.log_chunk_chars
        except (TypeError, ValueError):
            limit = self.log_chunk_chars
        if limit <= 0:
            limit = self.log_chunk_chars
        
        try:
            with open(log_file, 'r', encoding='utf-8') as f:
                f.seek(start)
                content = f.read(limit)
                new_pos = f.tell()
                truncated = bool(f.read(1))
            
            return {
                'content': content,
                'pos': new_pos,
                'status': status if status != 'unknown' else 'running',
                'truncated': truncated
            }
        except Exception:
            return {'content': '', 'pos': start, 'status': 'error', 'error': '日志读取失败', 'truncated': False}
    
    def get_all_tasks(self) -> List[Dict]:
        with self._lock:
            return [copy.deepcopy(t) for t in self.running_tasks.values()]
    
    def _task_age_hours(self, task: Dict, now: float = None) -> float:
        now = time.time() if now is None else now
        end_time = task.get('end_time')
        start_time = task.get('start_time')
        reference = end_time if self._is_number(end_time) else start_time if self._is_number(start_time) else now
        return max(0.0, (now - reference) / 3600)
    
    def _prune_tasks(self) -> int:
        """裁剪内存任务注册表：按 TTL 清理已结束任务，并按 max_tasks 保留最新的已结束任务。"""
        now = time.time()
        removed = 0
        with self._lock:
            for tid, task in list(self.running_tasks.items()):
                if task.get('status') == 'running':
                    continue
                if self._task_age_hours(task, now) >= self.task_ttl_hours:
                    self.running_tasks.pop(tid, None)
                    removed += 1
            
            if len(self.running_tasks) > self.max_tasks:
                finished = [
                    (tid, task) for tid, task in self.running_tasks.items()
                    if task.get('status') != 'running'
                ]
                finished.sort(key=lambda item: self._task_age_hours(item[1], now), reverse=True)
                for tid, _ in finished:
                    if len(self.running_tasks) <= self.max_tasks:
                        break
                    self.running_tasks.pop(tid, None)
                    removed += 1
            
            over_cap = len(self.running_tasks) - self.max_tasks
        
        if removed:
            print(f"清理过期/超量任务状态: {removed}")
        if over_cap > 0:
            print(f"运行中任务数超过上限 {over_cap} 个，已保留运行中任务不清理")
        return removed
    
    def kill_task(self, task_id: str) -> Dict:
        with self._lock:
            task = self.running_tasks.get(task_id)
            if not task:
                return {'success': False, 'error': gettext('errors.task_not_found'), 'conflict': True}
            if task.get('status') != 'running':
                return {
                    'success': False,
                    'error': gettext('errors.task_cannot_kill', status=task.get('status')),
                    'conflict': True,
                }
            if task.get('cancel_requested'):
                return {'success': False, 'error': '任务正在中止', 'conflict': True}
            pid = task.get('pid')
            if not pid:
                return {'success': False, 'error': gettext('errors.no_pid'), 'conflict': True}
            # 进程已结束则不能再标记中止，让工作线程落真实状态
            if not self._is_process_alive(pid):
                return {
                    'success': False,
                    'error': gettext('errors.task_cannot_kill', status='finished'),
                    'conflict': True,
                }
            # 原子占位：只有首个调用者能把运行中的任务标记为待中止，最终状态由后台线程写入
            task['cancel_requested'] = True
        
        try:
            try:
                pgid = os.getpgid(pid)
            except ProcessLookupError:
                pgid = pid
            os.killpg(pgid, signal.SIGTERM)
            
            # 给 CLI 的 SIGTERM 处理器留出基线回滚时间
            deadline = time.time() + self.kill_grace_seconds
            while time.time() < deadline:
                if not self._is_process_alive(pid):
                    break
                time.sleep(0.2)
            
            if self._is_process_alive(pid):
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            
            with self._lock:
                if task.get('status') == 'success':
                    # 进程已成功完成，不能改判为中止
                    return {
                        'success': False,
                        'error': gettext('errors.task_cannot_kill', status='success'),
                        'conflict': True,
                    }
                task['status'] = 'interrupted'
                task['end_time'] = time.time()
                task['rollback'] = 'triggered; see task log'
            
            self._save_task_status(task_id, task)
            
            log_file = task.get('log_file')
            if log_file and os.path.exists(log_file):
                with open(log_file, 'a', encoding='utf-8') as f:
                    f.write("\n" + "=" * 50 + "\n")
                    f.write(f"=== 任务被中止: {task_id} ===\n")
                    f.write("已向进程组发送 SIGTERM，触发基线回滚；结果见本日志。\n")
                    f.write(f"中止时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
            
            return {'success': True, 'message': gettext('messages.task_killed')}
        
        except ProcessLookupError:
            # 进程已自行结束：撤销中止标记，让后台线程记录真实返回码
            with self._lock:
                if task.get('status') == 'running':
                    task['cancel_requested'] = False
            return {'success': True, 'message': gettext('messages.process_gone')}
        
        except Exception:
            with self._lock:
                if self._is_process_alive(pid):
                    task['cancel_requested'] = False
                    task['status'] = 'running'
            return {'success': False, 'error': '中止任务失败'}
    
    def retry_task(self, task_id: str) -> Dict:
        task = self.get_task_info(task_id)
        if not task:
            return {'success': False, 'error': gettext('errors.task_not_found')}
        
        if task.get('status') not in ['failed', 'error', 'killed', 'interrupted']:
            return {
                'success': False,
                'error': gettext('errors.task_cannot_retry', status=task.get('status')),
                'conflict': True,
            }
        
        retry_count = task.get('retry_count', 0)
        if retry_count >= self.max_retries:
            return {'success': False, 'error': f'重试次数已达上限 {self.max_retries}'}
        last_retry = task.get('last_retry_time')
        if self._is_number(last_retry) and time.time() - last_retry < self.retry_cooldown_seconds:
            wait = int(self.retry_cooldown_seconds - (time.time() - last_retry))
            return {'success': False, 'error': f'重试过于频繁，请 {wait} 秒后再试'}
        
        task_type = task.get('type')
        params = task.get('params', {})
        
        if task_type == 'generate':
            result = self.generate_config_async(
                params.get('scenario'),
                params.get('features', []),
                params.get('output_file', 'feature_config.yaml'),
                params.get('configfile')
            )
        elif task_type == 'execute':
            result = self.execute_config_async(
                params.get('target_file'),
                params.get('features'),
                params.get('configfile')
            )
        elif task_type == 'install':
            result = self.install_library_async(
                params.get('library'),
                params.get('install_dir')
            )
        elif task_type == 'uninstall':
            result = self.uninstall_library_async(
                params.get('library')
            )
        elif task_type == 'basecfg':
            result = self.generate_basecfg_async(
                params.get('configfile')
            )
        else:
            return {'success': False, 'error': gettext('errors.unknown_task_type', type=task_type)}
        
        if result.get('task_id'):
            with self._lock:
                new_task = self.running_tasks.get(result['task_id'])
                if new_task is not None:
                    new_task['retry_count'] = retry_count + 1
                    new_task['root_task_id'] = task.get('root_task_id') or task_id
                    new_task['last_retry_time'] = time.time()
                live_task = self.running_tasks.get(task_id)
                if live_task is not None:
                    live_task['last_retry_time'] = time.time()
        return result
    
    def get_config_files(self) -> List[Dict]:
        files = []
        if not os.path.exists(self.output_dir):
            return files
        
        for f in os.listdir(self.output_dir):
            if f.endswith('.yaml') or f.endswith('.yml'):
                full_path = os.path.join(self.output_dir, f)
                stat = os.stat(full_path)
                files.append({
                    'name': f,
                    'path': full_path,
                    'size': stat.st_size,
                    'modified': stat.st_mtime
                })
        return sorted(files, key=lambda x: x['modified'], reverse=True)
    
    def _resolve_output_path(self, filename: str, allowed_suffixes=(".yaml", ".yml")) -> str:
        """将文件名安全解析为 output 目录内的真实路径，阻断目录穿越与软链接逃逸。"""
        if not isinstance(filename, str) or not filename:
            raise ValueError("Invalid file name")
        if os.path.isabs(filename) or os.path.basename(filename) != filename:
            raise ValueError("Invalid file name")
        if allowed_suffixes and not filename.lower().endswith(tuple(allowed_suffixes)):
            raise ValueError("Only YAML files are allowed")
        output_root = os.path.realpath(self.output_dir)
        full_path = os.path.realpath(os.path.join(output_root, filename))
        if os.path.commonpath([full_path, output_root]) != output_root:
            raise ValueError("Invalid file path")
        return full_path

    def get_config_content(self, filename: str) -> Optional[str]:
        try:
            full_path = self._resolve_output_path(filename)
        except ValueError:
            return None
        if not os.path.exists(full_path):
            return None
        try:
            with open(full_path, 'r', encoding='utf-8') as f:
                return f.read()
        except Exception:
            return None
    
    def save_config_content(self, filename: str, content: str) -> Dict:
        try:
            full_path = self._resolve_output_path(filename)
            with open(full_path, 'w', encoding='utf-8') as f:
                f.write(content)
            return {'success': True, 'message': gettext('messages.config_saved', filename=filename)}
        except ValueError:
            return {'success': False, 'error': '非法的文件名或路径'}
        except Exception:
            return {'success': False, 'error': '保存配置文件失败'}
    
    def delete_config_file(self, filename: str) -> Dict:
        try:
            full_path = self._resolve_output_path(filename)
            if os.path.exists(full_path):
                os.remove(full_path)
                return {'success': True, 'message': gettext('messages.config_deleted', filename=filename)}
            return {'success': False, 'error': gettext('errors.file_not_found')}
        except ValueError:
            return {'success': False, 'error': '非法的文件名或路径'}
        except Exception:
            return {'success': False, 'error': '删除配置文件失败'}
    
    def _save_task_status(self, task_id: str, task_info: Dict):
        status_file = os.path.join(self.logs_dir, f"{task_id}.status.json")
        with self._lock:
            snapshot = copy.deepcopy(task_info)
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{task_id}.", suffix=".tmp", dir=self.logs_dir, text=True
            )
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(snapshot, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, status_file)
            tmp_path = None
        except Exception as e:
            print(f"保存任务状态失败: {e}")
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
    
    def _load_task_status(self, task_id: str) -> Optional[Dict]:
        status_file = os.path.join(self.logs_dir, f"{task_id}.status.json")
        if not os.path.exists(status_file):
            return None
        try:
            with open(status_file, 'r', encoding='utf-8') as f:
                task = json.load(f)
            if not isinstance(task, dict):
                print(f"任务状态格式非法，已忽略: {status_file}")
                return None
            return task
        except Exception as e:
            print(f"加载任务状态失败: {e}")
            return None
    
    @staticmethod
    def _is_number(value) -> bool:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    
    def _is_process_alive(self, pid: int) -> bool:
        if not pid:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        # 僵尸进程仍能被 kill(0) 命中，但已不再执行，按“已退出”处理
        try:
            with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as f:
                state = f.read().split()[2]
            if state == "Z":
                return False
        except (OSError, IndexError):
            pass
        return True
    
    def _recover_tasks_on_startup(self):
        status_files = glob.glob(os.path.join(self.logs_dir, "*.status.json"))
        
        for status_file in status_files:
            task_id = os.path.basename(status_file).replace('.status.json', '')
            
            try:
                with open(status_file, 'r', encoding='utf-8') as f:
                    task = json.load(f)
            except (json.JSONDecodeError, IOError, OSError):
                continue
            
            try:
                # 启动恢复路径对磁盘上的状态文件做严格类型校验，避免单个坏文件导致 WebUI 无法启动
                if not isinstance(task, dict):
                    print(f"任务状态格式非法，已跳过: {status_file}")
                    continue
                status = task.get('status')
                pid = task.get('pid')
                if not isinstance(status, str):
                    print(f"任务状态字段非法，已跳过: {status_file}")
                    continue
                if pid is not None and not isinstance(pid, int):
                    pid = None
                    task['pid'] = None
                
                if status == 'running':
                    if self._is_process_alive(pid):
                        print(f"恢复运行中的任务: {task_id} (PID: {pid})")
                        with self._lock:
                            self.running_tasks[task_id] = task
                            self.task_counter += 1
                    else:
                        print(f"任务 {task_id} 进程已终止，更新状态")
                        task['status'] = 'failed'
                        task['end_time'] = time.time()
                        task['reason'] = '进程意外终止'
                        self._save_task_status(task_id, task)
                        
                        log_file = task.get('log_file')
                        if log_file and os.path.exists(log_file):
                            with open(log_file, 'a', encoding='utf-8') as f:
                                f.write("\n" + "=" * 50 + "\n")
                                f.write(f"=== 进程意外终止 (WebUI重启时检测) ===\n")
                                f.write(f"检测时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                
                elif status in ['success', 'failed', 'error', 'killed', 'interrupted']:
                    end_time = task.get('end_time')
                    start_time = task.get('start_time')
                    if not self._is_number(end_time):
                        end_time = start_time if self._is_number(start_time) else time.time()
                    age_hours = max(0.0, (time.time() - end_time) / 3600)
                    if age_hours < self.task_ttl_hours:
                        with self._lock:
                            self.running_tasks[task_id] = task
            except Exception as e:
                print(f"恢复任务状态失败，已跳过 {status_file}: {e}")
        
        self._prune_tasks()
    
    def _cleanup_on_exit(self):
        if self._cleaning_up:
            return
        
        self._cleaning_up = True
        print("\n正在清理运行中的任务...")
        
        with self._lock:
            running = [(tid, t) for tid, t in self.running_tasks.items()
                       if t.get('status') == 'running']
        
        for task_id, task in running:
            pid = task.get('pid')
            if pid and self._is_process_alive(pid):
                print(f"终止任务 {task_id} (PID: {pid})")
                try:
                    try:
                        pgid = os.getpgid(pid)
                    except ProcessLookupError:
                        pgid = pid
                    os.killpg(pgid, signal.SIGTERM)
                    deadline = time.time() + min(self.kill_grace_seconds, 10)
                    while time.time() < deadline:
                        if not self._is_process_alive(pid):
                            break
                        time.sleep(0.2)
                    if self._is_process_alive(pid):
                        os.killpg(pgid, signal.SIGKILL)
                except Exception as e:
                    print(f"终止任务 {task_id} 失败: {e}")
                
                task['status'] = 'killed'
                task['end_time'] = time.time()
                task['reason'] = 'WebUI退出时终止'
                self._save_task_status(task_id, task)
                
                log_file = task.get('log_file')
                if log_file and os.path.exists(log_file):
                    try:
                        with open(log_file, 'a', encoding='utf-8') as f:
                            f.write("\n" + "=" * 50 + "\n")
                            f.write(f"=== 任务因WebUI退出而终止 ===\n")
                            f.write(f"终止时间: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}\n")
                    except (IOError, OSError):
                        pass
        
        print("清理完成")
    
    def _signal_handler(self, signum, frame):
        if self._cleaning_up:
            return
        
        print(f"\n收到信号 {signum}，正在退出...")
        self._cleanup_on_exit()
        sys.exit(0)
