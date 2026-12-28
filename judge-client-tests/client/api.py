"""HTTP 传输层：按契约发送 PUT / GET，并把网络异常统一转换为 ApiResponse。

本层不做任何重试或轮询；重试策略由 client.poller 负责。
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import requests

from client import contract

# 网络异常分类
ERROR_TIMEOUT = "timeout"
ERROR_CONNECTION = "connection"
ERROR_NETWORK = "network"

_ERROR_LABELS = {
    ERROR_TIMEOUT: "无响应（请求超时）",
    ERROR_CONNECTION: "无响应（无法连接判题机）",
    ERROR_NETWORK: "无响应（网络异常）",
}


@dataclass
class ApiResponse:
    """一次 HTTP 调用的归一化结果（HTTP 响应与网络异常共用）。"""

    method: str
    job_id: str
    url: str
    status_code: int | None = None
    reason: str = ""
    body: Any = None
    raw_text: str = ""
    error_kind: str | None = None
    error_message: str | None = None
    elapsed_ms: int = 0
    meaning: str = ""

    @property
    def ok(self) -> bool:
        """是否收到 2xx 响应。"""
        return (
            self.error_kind is None
            and self.status_code is not None
            and 200 <= self.status_code < 300
        )

    @property
    def status_line(self) -> str:
        """用于展示的 HTTP 状态：如 ``202 Accepted``，或异常时的中文说明。"""
        if self.status_code is None:
            return _ERROR_LABELS.get(self.error_kind or "", "无响应")
        return f"{self.status_code} {self.reason}".strip()


class JudgeApi:
    """判题机接单层 HTTP 接口封装（仅 PUT / GET 两个端点）。"""

    def __init__(self, config: Any) -> None:
        self._config = config
        self._base_url = config.base_url.rstrip("/")
        self._session = requests.Session()
        # 判题机通常位于本机或内网，关闭环境代理读取，避免系统代理干扰本地请求
        self._session.trust_env = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def close(self) -> None:
        self._session.close()

    def __enter__(self) -> "JudgeApi":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    def build_url(self, job_id: str) -> str:
        """拼接任务 URL；job_id 作为单个路径段做百分号编码。"""
        path = contract.JOB_PATH_TEMPLATE.format(job_id=quote(job_id, safe=""))
        return self._base_url + path

    def put_job(self, job_id: str, payload: dict[str, Any]) -> ApiResponse:
        """PUT /judge_api/jobs/{job_id}：提交评测任务。"""
        contract.validate_job_id(job_id)
        contract.validate_put_payload(payload)
        return self._request("PUT", job_id, payload)

    def get_job(self, job_id: str) -> ApiResponse:
        """GET /judge_api/jobs/{job_id}：查询任务状态与结果。"""
        contract.validate_job_id(job_id)
        return self._request("GET", job_id, None)

    # ------------------------------------------------------------------
    # 内部实现
    # ------------------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self._config.token:
            headers["Authorization"] = f"Bearer {self._config.token}"
        return headers

    def _request(self, method: str, job_id: str, payload: dict[str, Any] | None) -> ApiResponse:
        url = self.build_url(job_id)
        started = time.perf_counter()
        try:
            response = self._session.request(
                method,
                url,
                json=payload,
                headers=self._headers(),
                timeout=self._config.timeout,
            )
        except requests.exceptions.ConnectTimeout as exc:
            # ConnectTimeout 同时继承 Timeout 与 ConnectionError；连接阶段超时
            # 说明服务未启动/地址不可达，归类为“无法连接”更准确
            return self._error_response(method, job_id, url, started, ERROR_CONNECTION, str(exc))
        except requests.exceptions.Timeout as exc:
            # 已建立连接，但判题机在超时时间内没有返回响应
            return self._error_response(method, job_id, url, started, ERROR_TIMEOUT, str(exc))
        except requests.exceptions.ConnectionError as exc:
            return self._error_response(method, job_id, url, started, ERROR_CONNECTION, str(exc))
        except requests.exceptions.RequestException as exc:
            return self._error_response(method, job_id, url, started, ERROR_NETWORK, str(exc))

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        raw_text = response.text or ""
        body = _try_parse_json(response, raw_text)
        meaning = self._meaning(method, response.status_code, response.reason or "")
        return ApiResponse(
            method=method,
            job_id=job_id,
            url=url,
            status_code=response.status_code,
            reason=response.reason or "",
            body=body,
            raw_text=raw_text,
            error_kind=None,
            error_message=None,
            elapsed_ms=elapsed_ms,
            meaning=meaning,
        )

    def _error_response(
        self,
        method: str,
        job_id: str,
        url: str,
        started: float,
        error_kind: str,
        error_message: str,
    ) -> ApiResponse:
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        if error_kind == ERROR_TIMEOUT:
            meaning = (
                f"请求超时：判题机在 {self._config.request_timeout:g} 秒内未响应，"
                "本次未获得任何结果"
            )
        elif error_kind == ERROR_CONNECTION:
            meaning = (
                f"无法连接判题机服务（{self._base_url}）："
                "连接被拒绝或连接超时，请确认服务已启动、地址与端口正确"
            )
        else:
            meaning = f"网络异常：请求未能完成（{error_message}）"
        return ApiResponse(
            method=method,
            job_id=job_id,
            url=url,
            status_code=None,
            reason="",
            body=None,
            raw_text="",
            error_kind=error_kind,
            error_message=error_message or error_kind,
            elapsed_ms=elapsed_ms,
            meaning=meaning,
        )

    def _meaning(self, method: str, status_code: int, reason: str) -> str:
        table = (
            contract.PUT_STATUS_MEANINGS
            if method == "PUT"
            else contract.GET_STATUS_MEANINGS
        )
        meaning = table.get(status_code)
        if meaning:
            return meaning
        return f"契约未定义的状态码 {status_code}（{reason or '无原因短语'}）"


def _try_parse_json(response: requests.Response, raw_text: str) -> Any:
    """响应体是 JSON 则返回解析结果，否则返回 None（原文保留在 raw_text）。"""
    if not raw_text.strip():
        return None
    try:
        return response.json()
    except ValueError:
        return None
