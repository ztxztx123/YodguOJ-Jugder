#!/usr/bin/env python3
"""YogduOJ 虚拟 HTTP 客户端 —— 一键端到端验收脚本。

用法（在 judge-client-tests/ 目录下）：
    python acceptance.py                    # auto：判题机可达则测真实服务，否则自动启动本地 Mock 桩
    python acceptance.py --mode mock        # 强制使用本地 Mock 桩（位于 tests/mock_judge_server.py）
    python acceptance.py --mode live --base-url http://127.0.0.1:5001   # 测真实判题机（Token 取 JUDGE_API_TOKEN）

Mock 桩只是 HTTP 测试替身，不编译、不执行、不下载题包，也不是判题机服务端实现。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import copy
import hashlib
import json
import os
import re
import socket
import sys
import threading

ROOT = os.path.dirname(os.path.abspath(__file__))
TESTS_DIR = os.path.join(ROOT, "tests")
for _p in (ROOT, TESTS_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config as config_module  # noqa: E402
from client import contract  # noqa: E402
from client.judge_client import JudgeClient, generate_job_id  # noqa: E402
from client.poller import PollController  # noqa: E402

TESTDATA_DIR = os.path.join(ROOT, "testdata")
FIXTURES_FILE = os.path.join(TESTDATA_DIR, "cases.json")
MOCK_TOKEN = "acceptance-mock-token"
UUID_V4_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$"
)
FIELD_SET = set(contract.PUT_BODY_FIELDS)


def has_contract_error_body(body) -> bool:
    """CONTRACT v1.1 §2.5：错误体 {"error": {"code": str, "message": str}}。"""
    if not isinstance(body, dict) or not isinstance(body.get("error"), dict):
        return False
    code, message = contract.extract_error(body)
    return isinstance(code, str) and bool(code) and isinstance(message, str) and bool(message)


def is_job_body(body, job_id: str) -> bool:
    """CONTRACT v1.1 §2.2/§2.3：响应体恰为 {job_id, status, result} 三个字段。"""
    return (
        isinstance(body, dict)
        and set(body.keys()) == {"job_id", "status", "result"}
        and body.get("job_id") == job_id
        and body.get("status") in contract.KNOWN_STATUSES
    )


def is_contract_result(result) -> bool:
    """CONTRACT v1.1 §2.4：result 仅含 verdict 与 diagnostics{compile_log, runtime_error}。"""
    if not isinstance(result, dict) or set(result.keys()) != set(contract.RESULT_KEYS):
        return False
    diagnostics = result.get("diagnostics")
    return (
        result.get("verdict") in contract.VERDICTS
        and isinstance(diagnostics, dict)
        and set(diagnostics.keys()) == set(contract.DIAGNOSTIC_KEYS)
    )


class Report:
    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0
        self.skipped = 0

    def info(self, text: str) -> None:
        print(f"[INFO] {text}")

    def ok(self, name: str, condition: bool, detail: str = "") -> bool:
        if condition:
            self.passed += 1
            print(f"[PASS] {name}" + (f" — {detail}" if detail else ""))
        else:
            self.failed += 1
            print(f"[FAIL] {name}" + (f" — {detail}" if detail else ""))
        return bool(condition)

    def skip(self, name: str, reason: str) -> None:
        self.skipped += 1
        print(f"[SKIP] {name} — {reason}")


def make_client(
    base_url: str,
    token: str,
    *,
    timeout: float = 3.0,
    poll_interval: float = 0.2,
    max_interval: float = 1.0,
    max_wait: float | None = None,
) -> JudgeClient:
    cfg = config_module.ClientConfig(
        base_url=base_url,
        token=token,
        request_timeout=timeout,
        poll_interval=poll_interval,
        poll_retry_max_interval=max_interval,
        poll_max_wait=max_wait,
    )
    return JudgeClient(cfg)


def concurrent_put_statuses(
    base_url: str, token: str, job_id: str, payload: dict, count: int = 20, timeout: float = 5.0
) -> list[int | None]:
    """按契约 E1 并发发送 count 个同 ID 同内容 PUT，返回各请求的 HTTP 状态码。

    每个线程使用独立的 JudgeClient（独立 HTTP 会话），避免共享 Session 的线程安全问题。
    网络异常或本地校验异常记为 None，用于暴露并发下任何未处理情况。
    """

    def one() -> int | None:
        with make_client(base_url, token, timeout=timeout) as worker:
            response = worker.submit_job(job_id, payload)
        return response.status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=count) as pool:
        futures = [pool.submit(one) for _ in range(count)]
        return [future.result() for future in futures]


def closed_port_url() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"http://127.0.0.1:{port}"


def load_fixtures() -> dict[str, dict]:
    """从 testdata/cases.json、源码文件与题包 ZIP 构造 Python3 / C++17 的 PUT 请求体。"""
    with open(FIXTURES_FILE, "r", encoding="utf-8") as fh:
        cases = json.load(fh)
    fixtures: dict[str, dict] = {}
    for language, case in cases.items():
        source_path = os.path.join(TESTDATA_DIR, case["source_file"])
        with open(source_path, "r", encoding="utf-8-sig") as fh:
            source = fh.read()
        # CONTRACT v1.1 §2.2：bundle_sha256 是题包 ZIP 完整字节的 SHA-256（小写十六进制）
        bundle_path = os.path.join(TESTDATA_DIR, case["bundle_zip"])
        with open(bundle_path, "rb") as fh:
            bundle_sha256 = hashlib.sha256(fh.read()).hexdigest()
        fixtures[language] = contract.build_put_payload(
            source_code=source,
            metadata=dict(case["metadata"]),
            bundle_sha256=bundle_sha256,
            bundle_url=case.get(
                "bundle_url", f"https://web.example.test/judge-bundles/{bundle_sha256}.zip"
            ),
        )
    return fixtures


def run_acceptance(
    base_url: str,
    token: str,
    report: Report,
    *,
    mock_state,
    poll_timeout: float,
) -> None:
    with make_client(base_url, token, max_wait=poll_timeout) as client:
        fixtures = load_fixtures()
        py_payload = fixtures[contract.LANG_PYTHON3]
        cpp_payload = fixtures[contract.LANG_CPP17]

        # ---------- 0. 测试数据只含契约四字段，metadata 只含 language ----------
        report.ok(
            "测试数据：Python3 / C++17 payload 均只含契约四字段",
            set(py_payload) == FIELD_SET
            and set(cpp_payload) == FIELD_SET
            and py_payload["metadata"] == {"language": "python3"}
            and cpp_payload["metadata"] == {"language": "cpp17"}
            and contract.SHA256_RE.match(py_payload["bundle_sha256"]) is not None,
            f"metadata={py_payload['metadata']} / {cpp_payload['metadata']}",
        )

        # ---------- 1. PUT 发单（Python3 / C++17 / UUID） ----------
        py_id = generate_job_id()
        report.ok("生成小写连字符 UUID v4", bool(UUID_V4_RE.match(py_id)), py_id)
        put_py = client.submit_job(py_id, py_payload)
        report.info(f"PUT Python3 -> HTTP {put_py.status_line} | {put_py.meaning}")
        report.ok(
            "PUT Python3 新任务返回 202 Accepted，且为 {job_id, status=QUEUED, result=null}",
            put_py.status_code == 202
            and put_py.ok
            and is_job_body(put_py.body, py_id)
            and put_py.body.get("status") == contract.STATUS_QUEUED
            and put_py.body.get("result") is None,
            f"HTTP {put_py.status_line}, body={put_py.body}",
        )

        cpp_id = generate_job_id()
        put_cpp = client.submit_job(cpp_id, cpp_payload)
        report.info(f"PUT C++17  -> HTTP {put_cpp.status_line} | {put_cpp.meaning}")
        report.ok(
            "PUT C++17 新任务返回 202 Accepted",
            put_cpp.status_code == 202 and put_cpp.ok and is_job_body(put_cpp.body, cpp_id),
            f"HTTP {put_cpp.status_line}, body={put_cpp.body}",
        )

        # ---------- 2. GET 查单 ----------
        get_py = client.query_job(py_id)
        status = contract.extract_job_status(get_py.body)
        result = contract.extract_job_result(get_py.body)
        report.info(
            f"GET {py_id} -> HTTP {get_py.status_line} | status={status} | result={result}"
        )
        report.ok(
            "GET 查询返回 200，响应为 {job_id, status, result} 且 status 合法",
            get_py.status_code == 200
            and is_job_body(get_py.body, py_id)
            and status in contract.KNOWN_STATUSES,
            f"HTTP {get_py.status_line}, status={status}, body={get_py.body}",
        )

        # ---------- 3. 自动轮询直到 FINISHED ----------
        events: list = []
        poll = client.poll_job(cpp_id, on_event=events.append)
        report.info(
            f"轮询 {cpp_id} -> outcome={poll.outcome}, rounds={poll.rounds}, "
            f"last_status={poll.last_status}, elapsed={poll.elapsed:.2f}s"
        )
        report.ok(
            "自动轮询直到 FINISHED，result 仅含 verdict 与 diagnostics{compile_log, runtime_error}",
            poll.finished
            and poll.last_status == contract.STATUS_FINISHED
            and isinstance(poll.last_result, dict)
            and is_contract_result(poll.last_result)
            and is_job_body(poll.last_response.body, cpp_id),
            f"result={poll.last_result}",
        )

        # ---------- 3b. FINISHED 后同内容再 PUT -> 200，结果不变（D3） ----------
        after_finish = client.submit_job(cpp_id, cpp_payload)
        report.info(f"FINISHED 后同内容 PUT {cpp_id} -> HTTP {after_finish.status_line}")
        report.ok(
            "FINISHED 后同内容再 PUT 返回 200，状态仍为 FINISHED 且结果不变（D3）",
            after_finish.status_code == 200
            and is_job_body(after_finish.body, cpp_id)
            and after_finish.body.get("status") == contract.STATUS_FINISHED
            and after_finish.body.get("result") == poll.last_result,
            f"HTTP {after_finish.status_line}, body={after_finish.body}",
        )

        # ---------- 4. 同 ID 重复提交相同内容 -> 200 ----------
        repeat = client.submit_job(py_id, py_payload)
        report.info(f"PUT 同 ID 同内容 -> HTTP {repeat.status_line} | {repeat.meaning}")
        report.ok(
            "同 job_id 重复提交相同内容返回 200 OK（幂等，响应仍为 {job_id, status, result}）",
            repeat.status_code == 200 and is_job_body(repeat.body, py_id),
            f"HTTP {repeat.status_line}, body={repeat.body}",
        )

        # ---------- 4b. 同 ID、四字段值不变但键序打乱 -> 200（B3） ----------
        reordered = {key: py_payload[key] for key in reversed(list(py_payload.keys()))}
        reorder_resp = client.submit_job(py_id, reordered)
        report.info(f"PUT 同 ID 键序打乱 -> HTTP {reorder_resp.status_line}")
        report.ok(
            "同 job_id、四字段值不变但键序不同仍按相同内容处理（200，B3）",
            reorder_resp.status_code == 200 and is_job_body(reorder_resp.body, py_id),
            f"HTTP {reorder_resp.status_line}, body={reorder_resp.body}",
        )

        # ---------- 4c. 20 个并发 PUT，同 ID 同内容（E1） ----------
        conc_id = generate_job_id()
        conc_statuses = concurrent_put_statuses(base_url, token, conc_id, py_payload)
        counts = {code: conc_statuses.count(code) for code in (202, 200, 409)}
        report.info(f"并发幂等（E1）{conc_id} -> {counts}, other={len(conc_statuses) - sum(counts.values())}")
        report.ok(
            "20 个并发 PUT（同 ID 同内容）：恰好 1 个 202、19 个 200、0 个 409（E1）",
            len(conc_statuses) == 20
            and counts[202] == 1
            and counts[200] == 19
            and counts[409] == 0,
            f"202={counts[202]}, 200={counts[200]}, 409={counts[409]}, "
            f"other={len(conc_statuses) - sum(counts.values())}",
        )
        conc_get = client.query_job(conc_id)
        report.ok(
            "并发提交后该 job_id 可正常查询（E1 后续）",
            conc_get.status_code == 200 and is_job_body(conc_get.body, conc_id),
            f"HTTP {conc_get.status_line}, body={conc_get.body}",
        )

        # ---------- 5. 同 ID 提交不同内容 -> 409 ----------
        different = copy.deepcopy(py_payload)
        different["source_code"] = (
            different["source_code"].rstrip("\n")
            + "\n# acceptance: different content for the same job_id\n"
        )
        conflict = client.submit_job(py_id, different)
        report.info(f"PUT 同 ID 异内容 -> HTTP {conflict.status_line} | {conflict.meaning}")
        report.ok(
            "同 job_id 提交不同内容返回 409 Conflict，错误体为 {error:{code,message}}",
            conflict.status_code == 409 and has_contract_error_body(conflict.body),
            f"HTTP {conflict.status_line}, body={conflict.body}",
        )

        # ---------- 6. 其他状态码：400 / 401 / 404 / 503 ----------
        bad = client.submit_job("NOT-A-UUID", py_payload)
        report.info(f"PUT 非法 job_id -> HTTP {bad.status_line} | {bad.meaning}")
        report.ok(
            "非法 job_id 返回 400 Bad Request，错误体为 {error:{code,message}}",
            bad.status_code == 400 and has_contract_error_body(bad.body),
            f"HTTP {bad.status_line}, body={bad.body}",
        )

        with make_client(base_url, token + "-wrong", max_wait=poll_timeout) as unauth:
            unauthorized = unauth.submit_job(generate_job_id(), py_payload)
        report.info(f"PUT 错误 Token -> HTTP {unauthorized.status_line} | {unauthorized.meaning}")
        report.ok(
            "错误 Token 返回 401 Unauthorized，错误体为 {error:{code,message}}",
            unauthorized.status_code == 401 and has_contract_error_body(unauthorized.body),
            f"HTTP {unauthorized.status_line}, body={unauthorized.body}",
        )

        missing = client.query_job(generate_job_id())
        report.info(f"GET 不存在的任务 -> HTTP {missing.status_line} | {missing.meaning}")
        report.ok(
            "查询不存在的任务返回 404 Not Found，错误体为 {error:{code,message}}",
            missing.status_code == 404 and has_contract_error_body(missing.body),
            f"HTTP {missing.status_line}, body={missing.body}",
        )

        if mock_state is not None:
            mock_state.fail_next = 1
            unavailable = client.query_job(py_id)
            report.info(f"GET 注入 503 -> HTTP {unavailable.status_line} | {unavailable.meaning}")
            report.ok(
                "判题机 503 被识别为暂时不可用（不崩溃），错误体为 {error:{code,message}}",
                unavailable.status_code == 503
                and "暂时不可用" in unavailable.meaning
                and has_contract_error_body(unavailable.body),
                f"HTTP {unavailable.status_line}, body={unavailable.body}",
            )
        else:
            report.skip("503 状态识别", "真实服务无法主动注入 503，需服务端故障或限流触发")

        # ---------- 7. 判题机不可用：不崩溃、归类为连接失败、轮询有界退出 ----------
        dead_url = closed_port_url()
        with make_client(dead_url, token, timeout=0.5) as dead:
            dead_put = dead.submit_job(generate_job_id(), py_payload)
            report.info(f"不可用地址 PUT -> {dead_put.status_line} | {dead_put.meaning}")
            report.ok(
                "判题机不可用：PUT 不崩溃并归类为连接失败",
                dead_put.status_code is None and dead_put.error_kind == "connection",
                f"error_kind={dead_put.error_kind}",
            )
            dead_get = dead.query_job(py_id)
            report.ok(
                "判题机不可用：GET 不崩溃并归类为连接失败",
                dead_get.status_code is None and dead_get.error_kind == "connection",
                f"error_kind={dead_get.error_kind}",
            )
            dead_poll = dead.poll_job(py_id, max_wait=0.6)
            report.ok(
                "判题机不可用：轮询按最大等待时间退出且不崩溃",
                dead_poll.outcome in ("time_limit", "stopped") and dead_poll.rounds >= 1,
                f"outcome={dead_poll.outcome}, rounds={dead_poll.rounds}",
            )

        # ---------- 8. Mock 专属：轮询抗 503 保留状态 + 手动停止 ----------
        if mock_state is None:
            report.skip("轮询抗 503 / 手动停止", "仅 Mock 模式可注入故障；真实服务可按 Ctrl+C 体验手动停止")
            return

        original_running = mock_state.running_after
        original_finish = mock_state.finish_after
        try:
            mock_state.running_after, mock_state.finish_after = 0, 4
            resilient_id = generate_job_id()
            client.submit_job(resilient_id, cpp_payload)
            retry_events: list = []
            injected = {"done": False}

            def on_event(event) -> None:
                retry_events.append(event)
                if (
                    event.kind == "active"
                    and event.status == contract.STATUS_RUNNING
                    and not injected["done"]
                ):
                    injected["done"] = True
                    mock_state.fail_next = 2  # 接下来的两次 GET 返回 503

            resilient = client.poll_job(resilient_id, on_event=on_event)
            retries = [e for e in retry_events if e.kind == "retry"]
            report.info(
                f"轮询抗 503 -> outcome={resilient.outcome}, retries="
                f"{[(e.response.status_code, e.status, e.delay) for e in retries]}"
            )
            report.ok(
                "轮询遇到 503 保留已知状态并退避重试，最终 FINISHED",
                resilient.finished
                and len(retries) == 2
                and all(e.response.status_code == 503 for e in retries)
                and all(e.status == contract.STATUS_RUNNING for e in retries)
                and retries[0].delay < retries[1].delay,
                f"retries={len(retries)}, final={resilient.last_status}",
            )

            mock_state.running_after, mock_state.finish_after = 0, 100000
            stop_id = generate_job_id()
            client.submit_job(stop_id, cpp_payload)
            controller = PollController()
            active_count = {"n": 0}

            def on_event_stop(event) -> None:
                if event.kind == "active":
                    active_count["n"] += 1
                    if active_count["n"] >= 2:
                        controller.stop()

            stopped = client.poll_job(stop_id, controller=controller, on_event=on_event_stop)
            report.info(
                f"手动停止 -> outcome={stopped.outcome}, last_status={stopped.last_status}, "
                f"rounds={stopped.rounds}"
            )
            report.ok(
                "自动轮询支持手动停止并保留最后已知状态",
                stopped.outcome == "stopped"
                and stopped.last_status == contract.STATUS_RUNNING
                and stopped.rounds == 2,
                f"outcome={stopped.outcome}, status={stopped.last_status}",
            )
        finally:
            mock_state.running_after, mock_state.finish_after = original_running, original_finish


def probe_reachable(base_url: str, token: str) -> bool:
    with make_client(base_url, token, timeout=0.8) as client:
        response = client.query_job(generate_job_id())
    return response.error_kind is None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="YogduOJ 虚拟 HTTP 客户端端到端验收")
    parser.add_argument("--mode", choices=("auto", "mock", "live"), default="auto",
                        help="auto=判题机可达则测真实服务，否则用本地 Mock 桩（默认）")
    parser.add_argument("--base-url", default=None, help="判题机服务地址（默认取 JUDGE_API_BASE_URL 或配置默认值）")
    parser.add_argument("--poll-timeout", type=float, default=120.0, help="轮询最长等待秒数（默认 120）")
    args = parser.parse_args(argv)

    env_token = os.environ.get(config_module.ENV_TOKEN, "").strip()
    base_url = (
        args.base_url
        or os.environ.get(config_module.ENV_BASE_URL)
        or config_module.DEFAULT_BASE_URL
    ).strip().rstrip("/")

    live = False
    if args.mode == "live":
        live = True
    elif args.mode == "auto":
        live = probe_reachable(base_url, env_token)
        if not live:
            print(
                f"[INFO] auto 未检测到可用判题机（{base_url}），自动改用内嵌 Mock 测试桩；"
                "以下结果不代表真实服务"
            )

    httpd = None
    mock_state = None
    if live:
        mode_label = "live"
        token = env_token
        print(f"[INFO] 验收模式: live（真实判题机 {base_url}；Token: {'已配置' if token else '未配置'}）")
        if not token:
            print("[WARN] 未配置 JUDGE_API_TOKEN，请求将不带 Authorization；鉴权相关项可能返回 401")
        with make_client(base_url, token, timeout=3.0) as probe_client:
            probe = probe_client.query_job(generate_job_id())
        if probe.error_kind is not None:
            print(f"[ERROR] 无法连接判题机 {base_url}: {probe.meaning}")
            print("[ERROR] live 模式不会回退到 Mock；请先启动判题机服务，或改用 --mode mock")
            return 2
    else:
        from mock_judge_server import MockJudgeState, create_server

        mode_label = "mock"
        mock_state = MockJudgeState(token=MOCK_TOKEN, running_after=1, finish_after=2)
        httpd = create_server("127.0.0.1", 0, mock_state)
        threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        ).start()
        base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
        token = MOCK_TOKEN
        print(f"[INFO] 验收模式: mock（内嵌测试桩 {base_url}，非判题机服务端）")

    report = Report()
    try:
        run_acceptance(base_url, token, report, mock_state=mock_state, poll_timeout=args.poll_timeout)
    finally:
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()

    print("-" * 60)
    if mode_label == "mock":
        print("验收模式: mock（内嵌 Mock 测试桩，非真实判题机；结果只代表测试桩行为）")
    else:
        print(f"验收模式: live（真实判题机 {base_url}）")
    print(f"验收汇总: PASS={report.passed}  FAIL={report.failed}  SKIP={report.skipped}")
    if report.failed:
        print("验收结果: 未通过")
        return 1
    print("验收结果: 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
