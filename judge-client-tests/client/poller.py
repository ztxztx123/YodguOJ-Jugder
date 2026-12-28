"""自动轮询：按契约跟踪任务状态直到 FINISHED，或由用户手动停止。

策略：
    * 首次立即查询，不等待；
    * QUEUED / RUNNING：等待 ``interval`` 秒后再查；
    * FINISHED：停止轮询并返回最终结果；
    * 请求超时 / 网络异常 / HTTP 503：保留最后已知状态，按指数退避重试
      （``interval * 2^(连续失败次数-1)``，上限 ``max_interval``）；
    * HTTP 400 / 401 / 404 或 200 但状态无法识别：停止轮询并报告原因；
    * 任意两次查询之间至少间隔 ``MIN_POLL_INTERVAL`` 秒，不会快速反复请求服务器；
    * 支持主线程 Ctrl+C 或其它线程调用 ``PollController.stop()`` 手动停止。
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from client import contract
from client.api import ApiResponse, JudgeApi

#: 两次查询之间的最小间隔（秒），防止客户端过快请求判题机
MIN_POLL_INTERVAL = 0.2

OUTCOME_MESSAGES = {
    "finished": "任务已评测完成（FINISHED），轮询结束",
    "stopped": "轮询已手动停止，保留最后已知状态",
    "time_limit": "已达到最大轮询等待时间，停止轮询（保留最后已知状态）",
    "not_found": "任务不存在（HTTP 404），停止轮询",
    "auth_error": "Token 无效或缺失（HTTP 401），停止轮询",
    "bad_request": "job_id 不合法（HTTP 400），停止轮询",
    "unexpected_state": "服务器返回 HTTP 200，但任务状态缺失或无法识别，停止轮询",
}


class PollController:
    """轮询控制器：主线程 Ctrl+C 或其它线程调用 ``stop()`` 均可停止轮询。"""

    def __init__(self) -> None:
        self._stop_event = threading.Event()

    @property
    def stop_event(self) -> threading.Event:
        return self._stop_event

    def stop(self) -> None:
        self._stop_event.set()

    def is_stopped(self) -> bool:
        return self._stop_event.is_set()


@dataclass
class PollEvent:
    """轮询过程中产生的一次事件，用于向调用方（如 CLI）实时汇报进度。"""

    kind: str  # active | finished | retry | time_limit | fatal
    round: int
    status: str | None = None
    result: Any = None
    delay: float | None = None
    response: ApiResponse | None = None
    message: str = ""


@dataclass
class PollResult:
    """一次自动轮询的最终结果。"""

    job_id: str
    outcome: str
    message: str
    last_status: str | None
    last_result: Any
    rounds: int
    last_response: ApiResponse | None
    events: list[PollEvent] = field(default_factory=list)
    elapsed: float = 0.0

    @property
    def finished(self) -> bool:
        return self.outcome == "finished"


def _retry_delay(interval: float, max_interval: float, failures: int) -> float:
    """连续失败 ``failures`` 次后的等待时间：指数退避，封顶 max_interval。"""
    exponent = min(max(failures - 1, 0), 16)
    return min(interval * (2 ** exponent), max_interval)


def poll_job(
    api: JudgeApi,
    job_id: str,
    *,
    interval: float,
    max_interval: float | None = None,
    max_wait: float | None = None,
    controller: PollController | None = None,
    on_event: Callable[[PollEvent], None] | None = None,
) -> PollResult:
    """轮询 ``job_id`` 直到 FINISHED、手动停止、遇到不可重试错误或达到 ``max_wait``。"""
    controller = controller or PollController()
    stop_event = controller.stop_event

    interval = max(float(interval), MIN_POLL_INTERVAL)
    max_interval = max(float(max_interval) if max_interval is not None else interval, interval)
    if max_wait is not None:
        max_wait = float(max_wait)

    started = time.monotonic()
    events: list[PollEvent] = []
    rounds = 0
    failures = 0
    last_status: str | None = None
    last_result: Any = None
    last_response: ApiResponse | None = None

    def emit(event: PollEvent) -> None:
        events.append(event)
        if on_event is not None:
            try:
                on_event(event)
            except Exception:  # noqa: BLE001 - 进度回调失败不应中断轮询
                pass

    def build_result(
        outcome: str,
        message: str | None = None,
        status: str | None = None,
        result: Any = None,
        preserve_unknown: bool = False,
    ) -> PollResult:
        if status is None and not preserve_unknown:
            status = last_status
        if result is None and not preserve_unknown:
            result = last_result
        return PollResult(
            job_id=job_id,
            outcome=outcome,
            message=message or OUTCOME_MESSAGES.get(outcome, outcome),
            last_status=status,
            last_result=result,
            rounds=rounds,
            last_response=last_response,
            events=events,
            elapsed=time.monotonic() - started,
        )

    def wait_limit_reached(delay: float) -> bool:
        """若再等待 delay 秒会超过 max_wait，则返回 True。"""
        if max_wait is None:
            return False
        return (time.monotonic() - started) + delay > max_wait

    try:
        while True:
            if stop_event.is_set():
                return build_result("stopped")

            rounds += 1
            response = api.get_job(job_id)
            last_response = response

            # ---- 暂时性故障：超时 / 网络异常 / 503 ----
            if response.error_kind is not None or response.status_code == 503:
                failures += 1
                delay = _retry_delay(interval, max_interval, failures)
                if wait_limit_reached(delay):
                    emit(
                        PollEvent(
                            kind="time_limit",
                            round=rounds,
                            status=last_status,
                            result=last_result,
                            delay=delay,
                            response=response,
                        )
                    )
                    return build_result("time_limit")
                emit(
                    PollEvent(
                        kind="retry",
                        round=rounds,
                        status=last_status,
                        result=last_result,
                        delay=delay,
                        response=response,
                    )
                )
                if stop_event.wait(delay):
                    return build_result("stopped")
                continue

            status_code = response.status_code

            # ---- HTTP 200：解析任务状态 ----
            if status_code == 200:
                status = contract.extract_job_status(response.body)
                result = contract.extract_job_result(response.body)

                if status in contract.ACTIVE_STATUSES:
                    failures = 0
                    last_status, last_result = status, result
                    if wait_limit_reached(interval):
                        emit(
                            PollEvent(
                                kind="time_limit",
                                round=rounds,
                                status=status,
                                result=result,
                                delay=interval,
                                response=response,
                            )
                        )
                        return build_result("time_limit")
                    emit(
                        PollEvent(
                            kind="active",
                            round=rounds,
                            status=status,
                            result=result,
                            delay=interval,
                            response=response,
                        )
                    )
                    if stop_event.wait(interval):
                        return build_result("stopped")
                    continue

                if status == contract.STATUS_FINISHED:
                    last_status, last_result = status, result
                    emit(
                        PollEvent(
                            kind="finished",
                            round=rounds,
                            status=status,
                            result=result,
                            response=response,
                        )
                    )
                    return build_result(
                        "finished", status=status, result=result, preserve_unknown=True
                    )

                # 200 但状态缺失或不在契约范围内：停止并报告，避免盲目死循环
                message = (
                    "服务器返回 HTTP 200，但任务状态缺失或无法识别"
                    f"（解析到: {status!r}；契约状态: "
                    f"{', '.join(contract.KNOWN_STATUSES)}），停止轮询"
                )
                emit(
                    PollEvent(
                        kind="fatal",
                        round=rounds,
                        status=status,
                        result=result,
                        response=response,
                        message=message,
                    )
                )
                return build_result(
                    "unexpected_state",
                    message=message,
                    status=status,
                    result=result,
                    preserve_unknown=True,
                )

            # ---- 不可重试的契约错误 ----
            if status_code == 404:
                emit(PollEvent(kind="fatal", round=rounds, response=response, message=OUTCOME_MESSAGES["not_found"]))
                return build_result("not_found")
            if status_code == 401:
                emit(PollEvent(kind="fatal", round=rounds, response=response, message=OUTCOME_MESSAGES["auth_error"]))
                return build_result("auth_error")
            if status_code == 400:
                emit(PollEvent(kind="fatal", round=rounds, response=response, message=OUTCOME_MESSAGES["bad_request"]))
                return build_result("bad_request")

            # ---- 契约未定义的状态码（如 5xx/429）：按暂时性故障退避重试 ----
            failures += 1
            delay = _retry_delay(interval, max_interval, failures)
            if wait_limit_reached(delay):
                emit(
                    PollEvent(
                        kind="time_limit",
                        round=rounds,
                        status=last_status,
                        result=last_result,
                        delay=delay,
                        response=response,
                        message=f"未预期的 HTTP {status_code}",
                    )
                )
                return build_result("time_limit")
            emit(
                PollEvent(
                    kind="retry",
                    round=rounds,
                    status=last_status,
                    result=last_result,
                    delay=delay,
                    response=response,
                    message=f"未预期的 HTTP {status_code}",
                )
            )
            if stop_event.wait(delay):
                return build_result("stopped")

    except KeyboardInterrupt:
        # 主线程 Ctrl+C：视为手动停止，保留已知状态并正常返回
        stop_event.set()
        return build_result("stopped")
