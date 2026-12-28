#!/usr/bin/env python3
"""本地契约桩服务（仅用于客户端验收的测试替身）。

重要说明：
    * 这不是判题机服务端实现，也不是对判题机核心代码的修改或替代；
    * 不编译、不执行、不下载题包、不做沙箱，只在内存中维护任务状态机；
    * 仅按 CONTRACT.md v1.1 的接口形状返回固定应答，用来验证虚拟 HTTP 客户端：
        PUT /judge_api/jobs/{job_id}   → 202 / 200 / 400 / 401 / 409 / 503
        GET /judge_api/jobs/{job_id}   → 200 / 400 / 401 / 404 / 503

单独运行（用于手工体验客户端）：
    python tests/mock_judge_server.py --port 5001 --token test-token
可选参数：
    --running-after N   第 N 次成功 GET 后进入 RUNNING（默认 1）
    --finish-after N    第 N+1 次成功 GET 后进入 FINISHED（默认 2）
    --fail-next N       前 N 个通过鉴权的请求直接返回 503（演示“暂时不可用”）
    --latency SECONDS   每个请求延迟响应（演示超时）
    --verbose           打印访问日志
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlsplit

JOBS_PATH_RE = re.compile(r"^/judge_api/jobs/([^/]+)$")
REQUIRED_FIELDS = ("source_code", "metadata", "bundle_sha256", "bundle_url")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
LOWER_HYPHEN_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

MOCK_RESULT = {
    # CONTRACT v1.1 §2.4：result 只含 verdict 与 diagnostics，不得新增其他字段
    "verdict": "AC",
    "diagnostics": {
        "compile_log": None,
        "runtime_error": None,
    },
}
SUPPORTED_LANGUAGES = ("cpp17", "python3")


class MockJudgeState:
    """桩服务的全部内存状态；测试中可直接修改属性来注入故障。"""

    def __init__(
        self,
        token: str = "test-token",
        running_after: int = 1,
        finish_after: int = 2,
    ) -> None:
        self.token = token
        self.running_after = running_after
        self.finish_after = finish_after
        self.lock = threading.Lock()
        self.jobs: dict[str, dict[str, Any]] = {}
        self.records: list[dict[str, Any]] = []  # 请求记录，供测试断言
        self.put_payloads: list[dict[str, Any]] = []  # 收到的原始 PUT 请求体
        self.fail_next: int = 0  # 接下来 N 个通过鉴权的请求返回 503
        self.latency: float = 0.0  # 响应前延迟秒数
        self.generation: int = 0  # 每次 reset 递增，用于丢弃上一个用例遗留的延迟请求

    def reset(self) -> None:
        with self.lock:
            self.generation += 1
            self.jobs.clear()
            self.records.clear()
            self.put_payloads.clear()
            self.fail_next = 0
            self.latency = 0.0

    def current_status(self, job: dict[str, Any]) -> str:
        polls = job["polls"]
        if polls <= self.running_after:
            return "QUEUED"
        if polls <= self.finish_after:
            return "RUNNING"
        return "FINISHED"

    def record(self, method: str, path: str, status: int, job_id: str | None = None) -> None:
        with self.lock:
            self.records.append(
                {
                    "t": time.monotonic(),
                    "method": method,
                    "path": path,
                    "status": status,
                    "job_id": job_id,
                }
            )


def _valid_payload(payload: Any) -> tuple[bool, str]:
    """校验四个契约字段；未知顶层字段按契约实现建议忽略，不参与比较。"""
    if not isinstance(payload, dict):
        return False, "body must be a JSON object"
    missing = sorted(set(REQUIRED_FIELDS) - set(payload.keys()))
    if missing:
        return False, f"missing required fields: {missing}"
    if not isinstance(payload["source_code"], str) or not payload["source_code"].strip():
        return False, "source_code must be a non-empty string"
    metadata = payload["metadata"]
    if not isinstance(metadata, dict) or not metadata:
        return False, "metadata must be a non-empty object"
    if metadata.get("language") not in SUPPORTED_LANGUAGES:
        return False, "metadata.language must be one of: cpp17, python3"
    if not isinstance(payload["bundle_sha256"], str) or not SHA256_RE.match(payload["bundle_sha256"]):
        return False, "bundle_sha256 must be 64 lowercase hex chars"
    if not isinstance(payload["bundle_url"], str) or not payload["bundle_url"].startswith(("http://", "https://")):
        return False, "bundle_url must start with http:// or https://"
    return True, ""


def _canonical(payload: dict[str, Any]) -> str:
    """按契约四字段做内容指纹（键序与空白不影响比较）。"""
    four = {name: payload[name] for name in REQUIRED_FIELDS}
    return json.dumps(four, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class MockJudgeHandler(BaseHTTPRequestHandler):
    server_version = "MockJudgeStub/1.0"
    protocol_version = "HTTP/1.1"

    # -- 基础工具 ----------------------------------------------------------
    @property
    def state(self) -> MockJudgeState:
        return self.server.state  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        if getattr(self.server, "verbose", False):  # type: ignore[attr-defined]
            super().log_message(fmt, *args)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_error(self, status: int, code: str, message: str) -> None:
        """契约 v1.1 §2.5 统一错误体：{"error": {"code", "message"}}。"""
        self._send_json(status, {"error": {"code": code, "message": message}})

    def _read_raw_body(self) -> bytes:
        """读取并清空请求体（keep-alive 连接上必须读完，否则会污染下一个请求）。"""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        return self.rfile.read(length) if length > 0 else b""

    @staticmethod
    def _parse_json(raw: bytes) -> tuple[Any, str | None]:
        if not raw:
            return None, "empty body"
        try:
            return json.loads(raw.decode("utf-8")), None
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            return None, f"invalid JSON: {exc}"

    def _prelude(self, method: str, path: str, job_id: str | None, generation: int) -> bool:
        """延迟模拟 + 鉴权 + 503 故障注入；返回 False 表示已应答（或已过期），调用方直接返回。"""
        state = self.state
        if state.latency > 0:
            time.sleep(state.latency)

        with state.lock:
            if generation != state.generation:
                # 上一个测试用例遗留的延迟请求：直接断开，不记录、不改状态
                self.close_connection = True
                return False

        expected = f"Bearer {state.token}"
        if self.headers.get("Authorization") != expected:
            state.record(method, path, 401, job_id)
            self._send_error(401, "UNAUTHORIZED", "invalid or missing bearer token")
            return False

        with state.lock:
            fail = state.fail_next > 0
            if fail:
                state.fail_next -= 1
        if fail:
            state.record(method, path, 503, job_id)
            self._send_error(503, "SERVICE_UNAVAILABLE", "judge is temporarily unavailable")
            return False
        return True

    # -- PUT /judge_api/jobs/{job_id} --------------------------------------
    def do_PUT(self) -> None:  # noqa: N802
        generation = self.state.generation
        raw_body = self._read_raw_body()
        path = urlsplit(self.path).path
        match = JOBS_PATH_RE.match(path)
        if not match:
            if self._prelude("PUT", path, None, generation):
                self._send_error(404, "NOT_FOUND", "unknown endpoint")
            return
        job_id = unquote(match.group(1))
        if not self._prelude("PUT", path, job_id, generation):
            return
        state = self.state

        if not LOWER_HYPHEN_UUID_RE.match(job_id):
            state.record("PUT", path, 400, job_id)
            self._send_error(400, "INVALID_JOB_ID", "job_id must be a lowercase hyphenated UUID")
            return

        payload, parse_error = self._parse_json(raw_body)
        if parse_error is not None:
            state.record("PUT", path, 400, job_id)
            self._send_error(400, "INVALID_JSON", parse_error)
            return
        ok, detail = _valid_payload(payload)
        if not ok:
            state.record("PUT", path, 400, job_id)
            self._send_error(400, "INVALID_REQUEST", detail)
            return

        canonical = _canonical(payload)
        with state.lock:
            state.put_payloads.append(payload)
            existing = state.jobs.get(job_id)
            if existing is None:
                state.jobs[job_id] = {
                    "canonical": canonical,
                    "polls": 0,
                    "result": None,
                    "created_at": time.monotonic(),
                }
                status_code = 202
                body = {"job_id": job_id, "status": "QUEUED", "result": None}
            elif existing["canonical"] == canonical:
                status_code = 200
                current = state.current_status(existing)
                if current == "FINISHED" and existing["result"] is None:
                    existing["result"] = dict(MOCK_RESULT)
                body = {
                    "job_id": job_id,
                    "status": current,
                    "result": existing["result"],
                }
            else:
                status_code = 409
                body = None
        state.record("PUT", path, status_code, job_id)
        if status_code == 409:
            self._send_error(409, "JOB_CONFLICT", "job_id already exists with different content")
        else:
            self._send_json(status_code, body)

    # -- GET /judge_api/jobs/{job_id} --------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        generation = self.state.generation
        path = urlsplit(self.path).path
        if path == "/":
            self._send_json(200, {"service": "mock-judge-stub", "note": "test double only"})
            return
        match = JOBS_PATH_RE.match(path)
        if not match:
            self._send_error(404, "NOT_FOUND", "unknown endpoint")
            return
        job_id = unquote(match.group(1))
        if not self._prelude("GET", path, job_id, generation):
            return
        state = self.state

        if not LOWER_HYPHEN_UUID_RE.match(job_id):
            state.record("GET", path, 400, job_id)
            self._send_error(400, "INVALID_JOB_ID", "job_id must be a lowercase hyphenated UUID")
            return

        with state.lock:
            job = state.jobs.get(job_id)
            if job is None:
                status_code, body = 404, None
            else:
                job["polls"] += 1
                status = state.current_status(job)
                if status == "FINISHED" and job["result"] is None:
                    job["result"] = dict(MOCK_RESULT)
                status_code = 200
                body = {"job_id": job_id, "status": status, "result": job["result"]}
        state.record("GET", path, status_code, job_id)
        if status_code == 404:
            self._send_error(404, "NOT_FOUND", "job does not exist")
        else:
            self._send_json(status_code, body)

    def _method_not_allowed(self) -> None:
        self._send_error(405, "METHOD_NOT_ALLOWED", "method not allowed")

    do_POST = _method_not_allowed  # noqa: N815
    do_DELETE = _method_not_allowed  # noqa: N815
    do_PATCH = _method_not_allowed  # noqa: N815


class MockJudgeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], state: MockJudgeState | None = None) -> None:
        super().__init__(address, MockJudgeHandler)
        self.state = state or MockJudgeState()
        self.verbose = False

    def handle_error(self, request: Any, client_address: Any) -> None:
        """客户端超时断开时连接会中断，属预期情况，不打印堆栈。"""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, TimeoutError, OSError)):
            return
        super().handle_error(request, client_address)


def create_server(
    host: str = "127.0.0.1",
    port: int = 0,
    state: MockJudgeState | None = None,
) -> MockJudgeServer:
    """创建桩服务（port=0 时由系统分配空闲端口）。"""
    return MockJudgeServer((host, port), state)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="本地契约桩服务（测试替身，不是判题机服务端）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=5001)
    parser.add_argument("--token", default="test-token")
    parser.add_argument("--running-after", type=int, default=1)
    parser.add_argument("--finish-after", type=int, default=2)
    parser.add_argument("--fail-next", type=int, default=0)
    parser.add_argument("--latency", type=float, default=0.0)
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)

    state = MockJudgeState(
        token=args.token,
        running_after=args.running_after,
        finish_after=args.finish_after,
    )
    state.fail_next = args.fail_next
    state.latency = args.latency
    server = create_server(args.host, args.port, state)
    server.verbose = args.verbose
    base_url = f"http://{args.host}:{server.server_address[1]}"
    print(f"[mock-judge] 测试桩已启动: {base_url}")
    print(f"[mock-judge] Token: {args.token}")
    print(f"[mock-judge] 状态推进: 第 1~{args.running_after} 次 GET=QUEUED, "
          f"第 {args.running_after + 1}~{args.finish_after} 次 GET=RUNNING, "
          f"第 {args.finish_after + 1} 次起 FINISHED")
    print("[mock-judge] 仅用于验收客户端，不执行任何真实编译/运行/题包下载。按 Ctrl+C 退出。")
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\n[mock-judge] 正在停止…")
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
