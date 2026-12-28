"""集中配置：判题机服务地址、服务 Token、请求超时、轮询间隔。

优先级：显式参数 > 环境变量 > 本文件默认值。
Token 不允许硬编码，只能通过环境变量 ``JUDGE_API_TOKEN``（或显式参数）注入。
"""
from __future__ import annotations

import os
from dataclasses import dataclass

# ---------- 默认值 ----------
DEFAULT_BASE_URL = "http://127.0.0.1:5001"
DEFAULT_TOKEN = ""  # 禁止硬编码 Token：请设置环境变量 JUDGE_API_TOKEN
DEFAULT_REQUEST_TIMEOUT = 5.0          # 单次 HTTP 请求超时（秒）
DEFAULT_POLL_INTERVAL = 2.0            # 轮询间隔（秒）
MIN_POLL_INTERVAL = 0.2                # 轮询间隔下限，防止过快反复请求判题机
DEFAULT_POLL_RETRY_MAX_INTERVAL = 30.0  # 超时/503 退避重试的最大间隔（秒）
DEFAULT_POLL_MAX_WAIT: float | None = None  # 单次自动轮询最长等待秒数；None 表示不限时
DEFAULT_BUNDLE_URL_TEMPLATE = (
    "https://bundles.example.invalid/bundles/{bundle_sha256}.zip"
)

# ---------- 环境变量名 ----------
ENV_BASE_URL = "JUDGE_API_BASE_URL"
ENV_TOKEN = "JUDGE_API_TOKEN"
ENV_REQUEST_TIMEOUT = "JUDGE_API_TIMEOUT"
ENV_POLL_INTERVAL = "JUDGE_API_POLL_INTERVAL"
ENV_POLL_RETRY_MAX_INTERVAL = "JUDGE_API_POLL_MAX_INTERVAL"
ENV_POLL_MAX_WAIT = "JUDGE_API_POLL_MAX_WAIT"


@dataclass(frozen=True)
class ClientConfig:
    """客户端全部可调参数。"""

    base_url: str = DEFAULT_BASE_URL
    token: str = DEFAULT_TOKEN
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT
    poll_interval: float = DEFAULT_POLL_INTERVAL
    poll_retry_max_interval: float = DEFAULT_POLL_RETRY_MAX_INTERVAL
    poll_max_wait: float | None = DEFAULT_POLL_MAX_WAIT
    default_bundle_url_template: str = DEFAULT_BUNDLE_URL_TEMPLATE

    def __post_init__(self) -> None:
        self.validate()

    @property
    def timeout(self) -> tuple[float, float]:
        """requests 使用的 (连接超时, 读取超时)。"""
        return (self.request_timeout, self.request_timeout)

    def validate(self) -> None:
        if not self.base_url or not self.base_url.startswith(("http://", "https://")):
            raise ValueError(
                f"base_url 必须以 http:// 或 https:// 开头，当前为: {self.base_url!r}"
            )
        if self.request_timeout <= 0:
            raise ValueError(f"request_timeout 必须大于 0，当前为: {self.request_timeout!r}")
        if self.poll_interval <= 0:
            raise ValueError(f"poll_interval 必须大于 0，当前为: {self.poll_interval!r}")
        if self.poll_interval < MIN_POLL_INTERVAL:
            raise ValueError(
                f"poll_interval 不能小于 {MIN_POLL_INTERVAL} 秒"
                f"（避免过快反复请求判题机），当前为: {self.poll_interval!r}"
            )
        if self.poll_retry_max_interval < self.poll_interval:
            raise ValueError(
                "poll_retry_max_interval 不能小于 poll_interval，"
                f"当前为 {self.poll_retry_max_interval!r} < {self.poll_interval!r}"
            )
        if self.poll_max_wait is not None and self.poll_max_wait <= 0:
            raise ValueError(f"poll_max_wait 必须大于 0 或为 None，当前为: {self.poll_max_wait!r}")
        try:
            self.default_bundle_url_template.format(bundle_sha256="0" * 64)
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError(
                "default_bundle_url_template 必须只包含 {bundle_sha256} 占位符: "
                f"{self.default_bundle_url_template!r}"
            ) from exc


def _env_value(name: str) -> str | None:
    raw = os.environ.get(name)
    if raw is None:
        return None
    raw = raw.strip()
    return raw if raw else None


def _parse_float(name: str, raw: str) -> float:
    try:
        return float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} 必须是数字，当前为: {raw!r}") from exc


def load_config(
    *,
    base_url: str | None = None,
    token: str | None = None,
    request_timeout: float | None = None,
    poll_interval: float | None = None,
    poll_retry_max_interval: float | None = None,
    poll_max_wait: float | None = None,
) -> ClientConfig:
    """读取配置：显式参数 > 环境变量 > 默认值。"""
    raw_base = base_url if base_url is not None else _env_value(ENV_BASE_URL)
    resolved_base = (raw_base or DEFAULT_BASE_URL).strip().rstrip("/")

    raw_token = token if token is not None else _env_value(ENV_TOKEN)
    resolved_token = (raw_token or "").strip()

    if request_timeout is not None:
        resolved_timeout = float(request_timeout)
    else:
        env_timeout = _env_value(ENV_REQUEST_TIMEOUT)
        resolved_timeout = (
            _parse_float(ENV_REQUEST_TIMEOUT, env_timeout)
            if env_timeout is not None
            else DEFAULT_REQUEST_TIMEOUT
        )

    if poll_interval is not None:
        resolved_interval = float(poll_interval)
    else:
        env_interval = _env_value(ENV_POLL_INTERVAL)
        resolved_interval = (
            _parse_float(ENV_POLL_INTERVAL, env_interval)
            if env_interval is not None
            else DEFAULT_POLL_INTERVAL
        )

    if poll_retry_max_interval is not None:
        resolved_retry_max = float(poll_retry_max_interval)
    else:
        env_retry_max = _env_value(ENV_POLL_RETRY_MAX_INTERVAL)
        resolved_retry_max = (
            _parse_float(ENV_POLL_RETRY_MAX_INTERVAL, env_retry_max)
            if env_retry_max is not None
            else DEFAULT_POLL_RETRY_MAX_INTERVAL
        )

    if poll_max_wait is not None:
        resolved_max_wait: float | None = float(poll_max_wait)
    else:
        env_max_wait = _env_value(ENV_POLL_MAX_WAIT)
        resolved_max_wait = (
            _parse_float(ENV_POLL_MAX_WAIT, env_max_wait)
            if env_max_wait is not None
            else DEFAULT_POLL_MAX_WAIT
        )

    return ClientConfig(
        base_url=resolved_base,
        token=resolved_token,
        request_timeout=resolved_timeout,
        poll_interval=resolved_interval,
        poll_retry_max_interval=resolved_retry_max,
        poll_max_wait=resolved_max_wait,
    )
