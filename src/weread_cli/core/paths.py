"""应用统一标识与默认本机数据、日志及缓存路径。"""

import os
from pathlib import Path

APP_NAME = "weread-cli"


def _xdg_base(env_name: str, fallback: str) -> Path:
    """读取 XDG 环境变量 env_name；未设置或空白时回退到用户主目录下的 fallback。"""
    configured = os.environ.get(env_name, "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path.home() / fallback


def config_path() -> Path:
    """返回用户只读 TOML 配置文件默认路径。"""
    return _xdg_base("XDG_CONFIG_HOME", ".config") / APP_NAME / "config.toml"


def progress_db_path() -> Path:
    """返回本地阅读记录与同步状态数据库默认路径。"""
    return _xdg_base("XDG_DATA_HOME", ".local/share") / APP_NAME / "progress.sqlite3"


def log_dir() -> Path:
    """返回本地轮转诊断日志默认目录。"""
    return _xdg_base("XDG_STATE_HOME", ".local/state") / APP_NAME


def cache_dir() -> Path:
    """返回本地缓存默认根目录。"""
    return _xdg_base("XDG_CACHE_HOME", ".cache") / APP_NAME


def resources_cache_dir() -> Path:
    """返回正文插图原始缓存默认目录，其父目录同时承载长期原始缓存 reading 与离书即销毁的会话临时目录 render。"""
    return cache_dir() / "resources"
