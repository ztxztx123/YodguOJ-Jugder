"""判题机配置加载：只负责读取、校验 config.json 和环境变量覆盖。

配置优先级（高 → 低）：环境变量 > config.json > 内置默认值。

config.json（默认放在仓库根目录，可用 JUDGE_CONFIG 指定其他路径）：
  {
    "host": "0.0.0.0",
    "port": 5001,
    "database_path": "judge.db",
    "service_token": "dev-token",
    "worker": {
      "work_seconds": 1.0,
      "idle_seconds": 0.05
    }
  }

环境变量覆盖：
  JUDGE_CONFIG                    配置文件路径（默认仓库根目录 config.json）
  HOST / PORT                     监听地址 / 端口
  JUDGE_DB                        数据库文件路径
  JUDGE_TOKEN                     服务令牌
  JUDGE_WORKER_WORK_SECONDS       假 worker 处理一条任务的耗时（秒）
  JUDGE_WORKER_IDLE_SECONDS       worker 空队列时的轮询间隔（秒）
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
DEFAULT_CONFIG_PATH = ROOT / "config.json"

DEFAULTS: dict[str, Any] = {
    "host": "0.0.0.0",
    "port": 5001,
    "database_path": "judge.db",
    "service_token": "dev-token",
    "worker": {
        "work_seconds": 1.0,
        "idle_seconds": 0.05,
    },
}

TOP_LEVEL_KEYS = {"host", "port", "database_path", "service_token", "worker"}
WORKER_KEYS = {"work_seconds", "idle_seconds"}


class ConfigError(ValueError):
    """配置文件缺失、JSON 格式错误或字段取值不合法。"""


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    database_path: str
    service_token: str
    worker_work_seconds: float
    worker_idle_seconds: float


def config_path() -> Path:
    """配置文件路径：JUDGE_CONFIG 优先，否则仓库根目录下的 config.json。"""
    return Path(os.environ.get("JUDGE_CONFIG", str(DEFAULT_CONFIG_PATH)))


def _read_json(path: Path) -> dict:
    if not path.is_file():
        raise ConfigError(f"config file not found: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"config file is not valid JSON: {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"config file must contain a JSON object: {path}")
    unknown = set(raw) - TOP_LEVEL_KEYS
    if unknown:
        raise ConfigError(f"unknown config keys: {', '.join(sorted(unknown))}")
    return raw


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or value.strip() == "":
        raise ConfigError(f"{name} must be a non-empty string")
    return value


def _require_int(value: Any, name: str, minimum: int, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        range_text = f">= {minimum}" if maximum is None else f"between {minimum} and {maximum}"
        raise ConfigError(f"{name} must be {range_text}")
    return value


def _require_number(value: Any, name: str, minimum: float, allow_equal: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{name} must be a number")
    number = float(value)
    if allow_equal:
        if number < minimum:
            raise ConfigError(f"{name} must be >= {minimum}")
    elif number <= minimum:
        raise ConfigError(f"{name} must be > {minimum}")
    return number


def _env_number(name: str, minimum: float, allow_equal: bool = False) -> float | None:
    text = os.environ.get(name)
    if text is None:
        return None
    try:
        number = float(text)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {text!r}") from exc
    if allow_equal:
        if number < minimum:
            raise ConfigError(f"{name} must be >= {minimum}")
    elif number <= minimum:
        raise ConfigError(f"{name} must be > {minimum}")
    return number


def load_config(path: str | os.PathLike | None = None) -> Config:
    """读取并校验配置；环境变量覆盖 JSON，JSON 覆盖内置默认值。"""
    cfg_path = Path(path) if path is not None else config_path()
    raw = _read_json(cfg_path)

    worker_raw = raw.get("worker", {})
    if not isinstance(worker_raw, dict):
        raise ConfigError("worker must be an object")
    unknown_worker = set(worker_raw) - WORKER_KEYS
    if unknown_worker:
        raise ConfigError(f"unknown worker keys: {', '.join(sorted(unknown_worker))}")

    host = os.environ.get("HOST", raw.get("host", DEFAULTS["host"]))
    if "PORT" in os.environ:
        try:
            port = int(os.environ["PORT"])
        except ValueError as exc:
            raise ConfigError(f"PORT must be an integer, got {os.environ['PORT']!r}") from exc
    else:
        port = raw.get("port", DEFAULTS["port"])
    database_path = os.environ.get(
        "JUDGE_DB", raw.get("database_path", DEFAULTS["database_path"])
    )
    service_token = os.environ.get(
        "JUDGE_TOKEN", raw.get("service_token", DEFAULTS["service_token"])
    )
    work_seconds = worker_raw.get("work_seconds", DEFAULTS["worker"]["work_seconds"])
    idle_seconds = worker_raw.get("idle_seconds", DEFAULTS["worker"]["idle_seconds"])

    env_work = _env_number("JUDGE_WORKER_WORK_SECONDS", 0)
    if env_work is not None:
        work_seconds = env_work
    env_idle = _env_number("JUDGE_WORKER_IDLE_SECONDS", 0, allow_equal=True)
    if env_idle is not None:
        idle_seconds = env_idle

    return Config(
        host=_require_str(host, "host"),
        port=_require_int(port, "port", 1, 65535),
        database_path=_require_str(database_path, "database_path"),
        service_token=_require_str(service_token, "service_token"),
        worker_work_seconds=_require_number(work_seconds, "worker.work_seconds", 0),
        worker_idle_seconds=_require_number(idle_seconds, "worker.idle_seconds", 0, allow_equal=True),
    )


def database_path() -> str:
    return load_config().database_path


def service_token() -> str:
    return load_config().service_token


def server_address() -> tuple[str, int]:
    cfg = load_config()
    return cfg.host, cfg.port


def worker_settings() -> tuple[float, float]:
    cfg = load_config()
    return cfg.worker_work_seconds, cfg.worker_idle_seconds
