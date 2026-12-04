"""应用统一标识与默认本机数据、日志及缓存路径。"""

from pathlib import Path

APP_NAME = "weread-cli"


def progress_db_path() -> Path:
    """返回本地阅读记录与同步状态数据库默认路径。"""
    return Path.home() / ".local/share" / APP_NAME / "progress.sqlite3"


def log_dir() -> Path:
    """返回本地轮转诊断日志默认目录。"""
    return Path.home() / ".local/state" / APP_NAME


def cache_dir() -> Path:
    """返回本地缓存默认根目录。"""
    return Path.home() / ".cache" / APP_NAME


def resources_cache_dir() -> Path:
    """返回正文插图原始缓存默认目录，其父目录同时承载长期原始缓存 reading 与离书即销毁的会话临时目录 render。"""
    return cache_dir() / "resources"
