# coding: utf-8
"""
Common database config file utilities for feature classes.
Provides parameter lookup and config file update logic for Kingbase, OpenGauss, and future database features.
"""
import os
import re
import logging
import shlex
import shutil
import tempfile

from src.utils.common import run_cmd

logger = logging.getLogger(__name__)

# 数据库配置项键名只允许普通标识符，值中禁止换行/回车/NUL，防止注入任意配置行
_SAFE_CONFIG_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")
_DENIED_CONFIG_KEYS = {
    "include",
    "include_dir",
    "include_if_exists",
    "hba_file",
    "ident_file",
    "local_preload_libraries",
    "shared_preload_libraries",
    "session_preload_libraries",
}


def _validate_config_entries(config_dict, keys_to_update):
    """在写盘前校验待写入的键值，拒绝危险键与可造成换行注入的值。"""
    for key in keys_to_update:
        if not isinstance(key, str) or not _SAFE_CONFIG_KEY_RE.match(key):
            raise ValueError(f"invalid config key: {key!r}")
        if key.lower() in _DENIED_CONFIG_KEYS:
            raise ValueError(f"config key is not allowed: {key}")
        value = config_dict[key]
        if value is None:
            continue
        text = str(value)
        if any(ch in text for ch in ("\n", "\r", "\x00")):
            raise ValueError(
                f"config value for {key} contains forbidden control characters"
            )


def find_gs_bin(bin_name="gs_ctl"):
    """探测 gs_ctl / gs_guc 可执行文件路径。

    覆盖常见安装目录；未命中返回 None（供调用方区分“未找到”与 PATH 兜底）。
    """
    candidates = [
        f"/opt/huawei/install/app/bin/{bin_name}",
        f"/usr/local/bin/{bin_name}",
        f"/usr/bin/{bin_name}",
        # 常见手动/OM 安装路径（通配 openGauss 安装根下的 app_* / app）
        f"/home/openGauss/install/app/bin/{bin_name}",
        f"/home/openGauss/app/bin/{bin_name}",
        f"/home/opengauss/app/bin/{bin_name}",
        f"/opt/openGauss/bin/{bin_name}",
    ]
    # 枚举 /home/openGauss/install 下的 app_* 目录
    for base in ("/home/openGauss/install", "/home/openGauss", "/home/opengauss", "/opt/openGauss", "/opt/huawei/install"):
        try:
            for entry in sorted(os.listdir(base)):
                p = os.path.join(base, entry, "bin", bin_name)
                if os.path.isfile(p):
                    return p
        except OSError:
            continue
    for p in candidates:
        if os.path.isfile(p):
            return p
    return None


def _run_gsctl(config_path, action, timeout=120):
    """以实例属主身份执行 gs_ctl <action> -D <DN>。
    action: "restart" | "reload"
    :return: (ok: bool, message: str)
    """
    import pwd
    dn = os.path.dirname(config_path)
    gs_ctl = find_gs_bin("gs_ctl")
    if not gs_ctl:
        logger.warning(f"gs_ctl not found. Please run 'gs_ctl {action} -D {dn}' manually.")
        return False, f"gs_ctl not found; please run manually: gs_ctl {action} -D {dn}"
    gs_bin_dir = os.path.dirname(gs_ctl)
    lib_dir = os.path.join(os.path.dirname(gs_bin_dir), "lib")
    run_env = {"LD_LIBRARY_PATH": lib_dir}
    try:
        owner = pwd.getpwuid(os.stat(dn).st_uid).pw_name
    except Exception:
        owner = None
    try:
        if os.geteuid() == 0 and owner and owner != "root":
            lib_export = f"export LD_LIBRARY_PATH={shlex.quote(lib_dir)}"
            cmd_str = f"{lib_export}; {shlex.quote(gs_ctl)} {action} -D {shlex.quote(dn)}"
            run_cmd(["su", "-", owner, "-c", cmd_str], timeout=timeout, check=True, env=run_env)
        else:
            run_cmd([gs_ctl, action, "-D", dn], timeout=timeout, check=True, env=run_env)
        logger.info(f"gs_ctl {action} via {gs_ctl} -D {dn} OK")
        return True, f"{action} OK."
    except RuntimeError as e:
        logger.error(f"gs_ctl {action} failed: {e}")
        return False, f"gs_ctl {action} failed: {e}"
    except Exception as e:
        logger.exception(f"Failed to {action} OpenGauss: {e}")
        return False, f"{action} exception: {e}"


def restart_opengauss_db(config_path, timeout=120):
    """重启 openGauss 数据库，使 postmaster 级参数生效。DN 目录取配置文件的父目录。"""
    return _run_gsctl(config_path, "restart", timeout=timeout)


def reload_opengauss_db(config_path, timeout=120):
    """重载(reload/SIGHUP) openGauss 配置，使普通(sighup 级)参数生效，无需重启。"""
    return _run_gsctl(config_path, "reload", timeout=timeout)

def get_config_file_lines(config_path):
    """Read config file lines, return list."""
    if os.path.exists(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            return f.readlines()
    return []

def find_last_value_in_config(key, config_lines):
    """Find last value for key in config file lines, ignoring comments."""
    values = []
    for line in config_lines:
        line_no_comment = line.split('#', 1)[0].strip()
        if not line_no_comment:
            continue
        if "=" in line_no_comment:
            k, v = line_no_comment.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k == key:
                values.append(v)
    return values[-1] if values else None

def update_config_file(config_path, config_dict, non_config_keys=None):
    """
    Update config file with values from config_dict.
    Only keys not in non_config_keys are updated.
    Preserves original line formatting (indentation, spacing, trailing comments).
    """
    if non_config_keys is None:
        non_config_keys = set()
    config_lines = get_config_file_lines(config_path)
    new_lines = config_lines[:]
    keys_to_update = {k for k in config_dict if k not in non_config_keys}
    try:
        _validate_config_entries(config_dict, keys_to_update)
    except ValueError as e:
        logger.error(f"Rejected config update for {config_path}: {e}")
        return False
    comment_chars = ('#', ';')
    # 记录每个key最后一次出现的行号
    last_occurrence = {}
    for idx, line in enumerate(config_lines):
        line_strip = line.strip()
        if not line_strip or "=" not in line_strip:
            continue
        # 跳过注释行
        if line_strip.startswith(comment_chars):
            continue
        k, v = line_strip.split("=", 1)
        k = k.strip()
        if k in keys_to_update:
            last_occurrence[k] = idx

    # 先处理已存在的（只改最后一个）
    for k in keys_to_update:
        if k in last_occurrence:
            idx = last_occurrence[k]
            if config_dict[k] is None:
                new_lines[idx] = None
            else:
                line = config_lines[idx]
                # 保留前导空白（缩进）
                prefix = line[:len(line) - len(line.lstrip())]
                eq_pos = line.find('=')
                if eq_pos != -1:
                    key_part = line[len(prefix):eq_pos + 1]
                    rhs = line[eq_pos + 1:]
                    val_start_spaces = rhs[:len(rhs) - len(rhs.lstrip())]
                    stripped_rhs = rhs.lstrip()

                    # 找到注释起始位置
                    comment_idx = len(stripped_rhs)
                    for c in comment_chars:
                        p = stripped_rhs.find(c)
                        if p != -1 and p < comment_idx:
                            comment_idx = p

                    val_and_padding = stripped_rhs[:comment_idx]
                    new_val_str = str(config_dict[k])
                    actual_old_val = val_and_padding.rstrip()
                    trailing_padding = val_and_padding[len(actual_old_val):]
                    after_part = stripped_rhs[comment_idx:]

                    new_lines[idx] = f"{prefix}{key_part}{val_start_spaces}{new_val_str}{trailing_padding}{after_part}"
                else:
                    new_lines[idx] = f"{prefix}{k} = {config_dict[k]}\n"

    # 再处理没出现过的，且值不为None，追加到文件末尾
    for k in keys_to_update:
        if k not in last_occurrence and config_dict[k] is not None:
            new_line = f"{k} = {config_dict[k]}\n"
            new_lines.append(new_line)

    # 删除被标记为None的行
    new_lines = [line for line in new_lines if line is not None]

    tmp_path = None
    try:
        # 写临时文件后原子替换，避免进程中断/磁盘满时留下半截配置导致数据库无法启动
        config_dir = os.path.dirname(os.path.abspath(config_path)) or "."
        fd, tmp_path = tempfile.mkstemp(prefix=".kaot_cfg_", dir=config_dir, text=True)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
            f.flush()
            os.fsync(f.fileno())
        
        if os.path.exists(config_path):
            # 保留原文件权限与属主，避免数据库属主/权限被临时文件覆盖
            try:
                st = os.stat(config_path)
                os.chmod(tmp_path, st.st_mode)
                os.chown(tmp_path, st.st_uid, st.st_gid)
            except OSError as e:
                logger.warning(f"Failed to preserve config file metadata: {e}")
            try:
                shutil.copy2(config_path, config_path + ".kaot.bak")
            except OSError as e:
                logger.warning(f"Failed to backup config file: {e}")
        
        os.replace(tmp_path, config_path)
        tmp_path = None
        return True
    except Exception as e:
        logger.exception(f"Failed to update config file: {e}")
        return False
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
