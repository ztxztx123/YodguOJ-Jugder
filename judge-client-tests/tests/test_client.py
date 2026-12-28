#!/usr/bin/env python3
"""虚拟 HTTP 客户端验收脚本。

运行（在 judge-client-tests/ 目录下）：
    python tests/test_client.py -v

说明：脚本内启动的 tests/mock_judge_server.py 只是“契约桩 / 测试替身”，
用于在真实判题机尚未就绪时验证客户端行为，不属于判题机服务端实现。
"""
from __future__ import annotations

import hashlib
import os
import re
import socket
import subprocess
import sys
import threading
import time
import unittest
import uuid

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_DIR = os.path.dirname(TESTS_DIR)
for _path in (PROJECT_DIR, TESTS_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import config as config_module  # noqa: E402
from client import contract  # noqa: E402
from client.api import ApiResponse  # noqa: E402
from client.judge_client import JudgeClient, compute_bundle_sha256, generate_job_id  # noqa: E402
from client.poller import PollController  # noqa: E402
from mock_judge_server import MockJudgeState, create_server  # noqa: E402

TOKEN = "test-token-123456"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
FIELD_SET = {"source_code", "metadata", "bundle_sha256", "bundle_url"}


def free_port() -> int:
    """获取一个当前未被监听的本地端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ClientAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.state = MockJudgeState(token=TOKEN, running_after=1, finish_after=2)
        cls.httpd = create_server("127.0.0.1", 0, cls.state)
        cls.base_url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        cls.thread = threading.Thread(
            target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.thread.join(timeout=3)

    def setUp(self) -> None:
        self.state.reset()
        self.state.token = TOKEN
        self.state.running_after = 1
        self.state.finish_after = 2

    # ------------------------------------------------------------------
    # 测试辅助
    # ------------------------------------------------------------------
    def make_client(
        self,
        *,
        token: str = TOKEN,
        base_url: str | None = None,
        timeout: float = 1.0,
        poll_interval: float = 0.2,
        max_interval: float = 0.8,
        max_wait: float | None = None,
    ) -> JudgeClient:
        client = JudgeClient(
            config_module.ClientConfig(
                base_url=base_url or self.base_url,
                token=token,
                request_timeout=timeout,
                poll_interval=poll_interval,
                poll_retry_max_interval=max_interval,
                poll_max_wait=max_wait,
            )
        )
        self.addCleanup(client.close)
        return client

    @staticmethod
    def new_job_id() -> str:
        return str(uuid.uuid4())

    @staticmethod
    def make_payload(source: str = "print(1 + 1)\n", language: str = "python3") -> dict:
        bundle_sha = hashlib.sha256(b"mock-bundle-bytes").hexdigest()
        return {
            "source_code": source,
            "metadata": {"language": language},
            "bundle_sha256": bundle_sha,
            "bundle_url": f"https://bundles.example.invalid/bundles/{bundle_sha}.zip",
        }

    def put_job(self, client: JudgeClient, job_id: str | None = None, payload: dict | None = None) -> str:
        job_id = job_id or self.new_job_id()
        response = client.submit_job(job_id, payload or self.make_payload())
        self.assertEqual(response.status_code, 202, msg=f"创建任务失败: {response}")
        return job_id

    def get_records(self) -> list[dict]:
        return [r for r in self.state.records if r["method"] == "GET"]

    # ==================================================================
    # 一、PUT 发单
    # ==================================================================
    def test_01_put_new_job_returns_202_and_exact_contract_request(self) -> None:
        client = self.make_client()
        job_id = self.new_job_id()
        payload = self.make_payload()

        response = client.submit_job(job_id, payload)

        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.reason, "Accepted")
        self.assertEqual(response.status_line, "202 Accepted")
        self.assertTrue(response.ok)
        self.assertEqual(response.body, {"job_id": job_id, "status": "QUEUED", "result": None})
        self.assertIn("已受理", response.meaning)
        self.assertEqual(response.method, "PUT")
        self.assertEqual(response.url, f"{self.base_url}/judge_api/jobs/{job_id}")
        self.assertEqual(response.elapsed_ms >= 0, True)

        # 服务端实际收到的请求
        puts = [r for r in self.state.records if r["method"] == "PUT"]
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["path"], f"/judge_api/jobs/{job_id}")
        self.assertEqual(puts[0]["status"], 202)
        self.assertEqual(len(self.state.put_payloads), 1)
        received = self.state.put_payloads[0]
        self.assertEqual(set(received.keys()), FIELD_SET)
        self.assertEqual(received, payload)
        self.assertIn(job_id, self.state.jobs)

    def test_02_put_identical_resubmit_returns_200(self) -> None:
        client = self.make_client()
        job_id = self.new_job_id()
        payload = self.make_payload()

        first = client.submit_job(job_id, payload)
        second = client.submit_job(job_id, payload)

        self.assertEqual(first.status_code, 202)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(second.reason, "OK")
        self.assertTrue(second.ok)
        self.assertIn("幂等", second.meaning)
        self.assertIn("重复提交", second.meaning)
        self.assertEqual(second.body["job_id"], job_id)
        self.assertEqual(second.body["status"], "QUEUED")
        self.assertIsNone(second.body["result"])
        self.assertEqual(len(self.state.jobs), 1)  # 未创建重复任务

        # 键序打乱但四字段值不变：仍按相同内容处理（CONTRACT §3 / B3）
        reordered = {key: payload[key] for key in reversed(list(payload.keys()))}
        third = client.submit_job(job_id, reordered)
        self.assertEqual(third.status_code, 200)
        self.assertEqual(third.body["job_id"], job_id)
        self.assertEqual(len(self.state.jobs), 1)

    def test_03_put_same_id_different_content_returns_409(self) -> None:
        client = self.make_client()
        job_id = self.new_job_id()
        payload = self.make_payload("print(1 + 1)\n")

        first = client.submit_job(job_id, payload)
        modified = dict(payload)
        modified["source_code"] = "print(2 + 2)\n"
        second = client.submit_job(job_id, modified)

        self.assertEqual(first.status_code, 202)
        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.reason, "Conflict")
        self.assertFalse(second.ok)
        self.assertIn("冲突", second.meaning)
        self.assertEqual(second.body["error"]["code"], "JOB_CONFLICT")
        self.assertIn("different content", second.body["error"]["message"])
        self.assertEqual(len(self.state.jobs), 1)
        # 原任务内容未被覆盖
        stored_sha = hashlib.sha256(payload["source_code"].encode()).hexdigest()
        self.assertEqual(stored_sha, hashlib.sha256(b"print(1 + 1)\n").hexdigest())

    def test_04_put_invalid_job_id_returns_400(self) -> None:
        client = self.make_client()
        response = client.submit_job("NOT-A-VALID-UUID", self.make_payload())

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.reason, "Bad Request")
        self.assertIn("不合法", response.meaning)
        self.assertEqual(response.body["error"]["code"], "INVALID_JOB_ID")
        self.assertEqual(len(self.state.jobs), 0)

    def test_05_put_with_wrong_token_returns_401(self) -> None:
        client = self.make_client(token="wrong-token")
        response = client.submit_job(self.new_job_id(), self.make_payload())

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.reason, "Unauthorized")
        self.assertIn("Token", response.meaning)
        self.assertEqual(self.state.records[-1]["status"], 401)
        self.assertEqual(len(self.state.jobs), 0)

    def test_06_put_when_service_unavailable_returns_503_then_recovers(self) -> None:
        client = self.make_client()
        job_id = self.new_job_id()
        payload = self.make_payload()
        self.state.fail_next = 1

        first = client.submit_job(job_id, payload)
        self.assertEqual(first.status_code, 503)
        self.assertEqual(first.reason, "Service Unavailable")
        self.assertIn("暂时不可用", first.meaning)
        self.assertFalse(first.ok)
        self.assertNotIn(job_id, self.state.jobs)  # 503 时未受理

        second = client.submit_job(job_id, payload)
        self.assertEqual(second.status_code, 202)
        self.assertIn(job_id, self.state.jobs)

    def test_07_invalid_payload_fields_rejected_locally(self) -> None:
        client = self.make_client()
        job_id = self.new_job_id()
        payload = self.make_payload()

        invalid_payloads = {
            "多余字段": {**payload, "extra_field": "not allowed"},
            "缺少字段": {k: v for k, v in payload.items() if k != "bundle_url"},
            "source_code 为空": {**payload, "source_code": "  \n"},
            "source_code 类型错误": {**payload, "source_code": 123},
            "metadata 非对象": {**payload, "metadata": "python3"},
            "metadata 为空": {**payload, "metadata": {}},
            "metadata 缺少 language": {**payload, "metadata": {"time_limit_ms": 2000}},
            "metadata.language 非法": {**payload, "metadata": {"language": "java"}},
            "bundle_sha256 非 64 位小写十六进制": {**payload, "bundle_sha256": "ABC"},
            "bundle_url 非 http(s)": {**payload, "bundle_url": "ftp://example.test/b.zip"},
            "请求体非对象": ["not", "an", "object"],
        }
        for label, bad_payload in invalid_payloads.items():
            with self.subTest(label=label):
                with self.assertRaises(contract.PayloadValidationError):
                    client.submit_job(job_id, bad_payload)

        self.assertEqual(self.state.records, [])  # 非法请求体不会发出网络请求

    # ==================================================================
    # 二、GET 查单
    # ==================================================================
    def test_08_get_job_progresses_queued_running_finished(self) -> None:
        client = self.make_client()
        job_id = self.put_job(client)

        first = client.query_job(job_id)
        second = client.query_job(job_id)
        third = client.query_job(job_id)

        for response in (first, second, third):
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.body["job_id"], job_id)
            self.assertEqual(response.method, "GET")
            self.assertIn("查询成功", response.meaning)

        self.assertEqual(contract.extract_job_status(first.body), "QUEUED")
        self.assertIsNone(contract.extract_job_result(first.body))
        self.assertEqual(first.body["result"], None)

        self.assertEqual(contract.extract_job_status(second.body), "RUNNING")
        self.assertIsNone(contract.extract_job_result(second.body))

        self.assertEqual(contract.extract_job_status(third.body), "FINISHED")
        result = contract.extract_job_result(third.body)
        self.assertIsInstance(result, dict)
        self.assertEqual(set(result.keys()), {"verdict", "diagnostics"})
        self.assertEqual(result["verdict"], "AC")
        self.assertEqual(result["diagnostics"], {"compile_log": None, "runtime_error": None})

        paths = [r["path"] for r in self.get_records()]
        self.assertEqual(paths, [f"/judge_api/jobs/{job_id}"] * 3)

    def test_09_get_404_401_400_503(self) -> None:
        client = self.make_client()
        job_id = self.put_job(client)

        missing = client.query_job(self.new_job_id())
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.reason, "Not Found")
        self.assertIn("任务不存在", missing.meaning)
        self.assertIsNone(contract.extract_job_status(missing.body))

        unauthorized = self.make_client(token="bad-token").query_job(job_id)
        self.assertEqual(unauthorized.status_code, 401)
        self.assertIn("Token", unauthorized.meaning)

        bad = client.query_job("NOT-A-VALID-UUID")
        self.assertEqual(bad.status_code, 400)
        self.assertIn("不合法", bad.meaning)

        self.state.fail_next = 1
        unavailable = client.query_job(job_id)
        self.assertEqual(unavailable.status_code, 503)
        self.assertIn("暂时不可用", unavailable.meaning)
        # 503 之后服务恢复，同一 job_id 仍可正常查询
        recovered = client.query_job(job_id)
        self.assertEqual(recovered.status_code, 200)
        self.assertEqual(contract.extract_job_status(recovered.body), "QUEUED")

    # ==================================================================
    # 三、请求构造：UUID 与四字段
    # ==================================================================
    def test_10_generate_job_id_is_lowercase_hyphenated_uuid_v4(self) -> None:
        ids = [generate_job_id() for _ in range(50)]
        for job_id in ids:
            self.assertEqual(len(job_id), 36)
            self.assertRegex(job_id, UUID_RE)
            self.assertEqual(job_id, job_id.lower())
            self.assertEqual(job_id[14], "4")  # UUID 版本位
            self.assertIn(job_id[19], "89ab")  # variant 位
        self.assertEqual(len(set(ids)), 50)

    def test_11_build_job_payload_supports_python3_and_cpp17(self) -> None:
        client = self.make_client()
        py_payload = client.build_job_payload(
            language=contract.LANG_PYTHON3, source_code="print(1)\n"
        )
        cpp_payload = client.build_job_payload(
            language=contract.LANG_CPP17, source_code="int main() { return 0; }\n"
        )
        for payload in (py_payload, cpp_payload):
            self.assertEqual(set(payload.keys()), FIELD_SET)
            self.assertEqual(payload["bundle_sha256"], compute_bundle_sha256(payload["source_code"]))
            self.assertRegex(payload["bundle_sha256"], r"^[0-9a-f]{64}$")
            self.assertTrue(payload["bundle_url"].startswith("https://"))
        self.assertEqual(py_payload["metadata"], {"language": "python3"})
        self.assertEqual(cpp_payload["metadata"], {"language": "cpp17"})
        self.assertIsNot(py_payload["metadata"], cpp_payload["metadata"])

        # CONTRACT v1.1 §2.2：metadata.language 必填且仅支持 cpp17 / python3
        with self.assertRaises(contract.PayloadValidationError):
            client.build_job_payload(language="java", source_code="class Main {}\n")
        with self.assertRaises(contract.PayloadValidationError):
            contract.build_put_payload(
                source_code="print(1)\n",
                metadata={"time_limit_ms": 2000},
                bundle_sha256="0" * 64,
                bundle_url="https://web.example.test/b.zip",
            )

    # ==================================================================
    # 四、自动轮询
    # ==================================================================
    def test_12_poll_until_finished(self) -> None:
        client = self.make_client()
        job_id = self.put_job(client)
        events = []

        result = client.poll_job(job_id, on_event=events.append)

        self.assertTrue(result.finished)
        self.assertEqual(result.outcome, "finished")
        self.assertEqual(result.last_status, "FINISHED")
        self.assertEqual(result.last_result["verdict"], "AC")
        self.assertEqual(result.rounds, 3)
        self.assertIn("FINISHED", result.message)
        self.assertEqual(
            [(e.kind, e.status) for e in events],
            [("active", "QUEUED"), ("active", "RUNNING"), ("finished", "FINISHED")],
        )
        self.assertAlmostEqual(events[0].delay, 0.2, places=6)
        self.assertAlmostEqual(events[1].delay, 0.2, places=6)

        # 不会快速反复请求：3 次 GET 之间都保持了轮询间隔
        gets = self.get_records()
        self.assertEqual(len(gets), 3)
        self.assertGreaterEqual(gets[1]["t"] - gets[0]["t"], 0.18)
        self.assertGreaterEqual(gets[2]["t"] - gets[1]["t"], 0.18)
        self.assertGreaterEqual(result.elapsed, 0.35)

    def test_13_poll_retries_503_and_preserves_last_known_status(self) -> None:
        self.state.running_after = 0
        self.state.finish_after = 4
        client = self.make_client(max_interval=0.8)
        job_id = self.put_job(client)
        events = []
        injected = {"done": False}

        def on_event(event) -> None:
            events.append(event)
            if event.kind == "active" and event.status == "RUNNING" and not injected["done"]:
                injected["done"] = True
                self.state.fail_next = 2  # 让接下来的两次 GET 返回 503

        result = client.poll_job(job_id, on_event=on_event)

        self.assertTrue(injected["done"])
        self.assertEqual(result.outcome, "finished")
        self.assertEqual(result.last_status, "FINISHED")
        self.assertEqual(result.last_result["verdict"], "AC")

        retries = [e for e in events if e.kind == "retry"]
        self.assertEqual(len(retries), 2)
        self.assertEqual([e.response.status_code for e in retries], [503, 503])
        # 503 期间保留最后已知状态 RUNNING，并在之后继续轮询
        self.assertEqual([e.status for e in retries], ["RUNNING", "RUNNING"])
        self.assertAlmostEqual(retries[0].delay, 0.2, places=6)
        self.assertAlmostEqual(retries[1].delay, 0.4, places=6)  # 指数退避

        get_statuses = [r["status"] for r in self.get_records()]
        self.assertEqual(get_statuses, [200, 503, 503, 200, 200, 200, 200])
        self.assertEqual(events[-1].kind, "finished")

    def test_14_poll_request_timeout_is_retried_then_hits_max_wait(self) -> None:
        normal = self.make_client()
        job_id = self.put_job(normal)
        self.state.latency = 0.5
        slow = self.make_client(timeout=0.15, poll_interval=0.2, max_interval=0.8, max_wait=0.8)
        events = []

        result = slow.poll_job(job_id, on_event=events.append)

        self.assertEqual(result.outcome, "time_limit")
        self.assertEqual(result.rounds, 2)
        self.assertIsNone(result.last_status)
        self.assertIsNone(result.last_result)
        self.assertIn("最大轮询等待时间", result.message)
        self.assertEqual([e.kind for e in events], ["retry", "time_limit"])
        self.assertEqual(events[0].response.error_kind, "timeout")
        self.assertEqual(events[0].response.status_code, None)
        self.assertIn("请求超时", events[0].response.meaning)
        self.assertAlmostEqual(events[0].delay, 0.2, places=6)
        self.assertLess(result.elapsed, 3.0)

    def test_15_poll_manual_stop_keeps_last_status(self) -> None:
        self.state.running_after = 0
        self.state.finish_after = 100000
        client = self.make_client()
        job_id = self.put_job(client)
        controller = PollController()
        events = []

        def on_event(event) -> None:
            events.append(event)
            if event.kind == "active" and sum(1 for e in events if e.kind == "active") == 2:
                controller.stop()  # 模拟另一线程 / 手动停止

        result = client.poll_job(job_id, controller=controller, on_event=on_event)

        self.assertEqual(result.outcome, "stopped")
        self.assertTrue(controller.is_stopped())
        self.assertIn("手动停止", result.message)
        self.assertEqual(result.last_status, "RUNNING")
        self.assertIsNone(result.last_result)
        self.assertEqual(result.rounds, 2)
        self.assertEqual(len(self.get_records()), 2)  # 停止后不再发请求
        self.assertLess(result.elapsed, 1.0)

    def test_16_poll_handles_keyboard_interrupt_as_manual_stop(self) -> None:
        client = self.make_client()
        job_id = self.put_job(client)
        original_get = client.api.get_job
        calls = {"n": 0}

        def interrupting_get(target_id: str) -> ApiResponse:
            calls["n"] += 1
            raise KeyboardInterrupt

        client.api.get_job = interrupting_get  # type: ignore[method-assign]
        try:
            result = client.poll_job(job_id)
        finally:
            client.api.get_job = original_get  # type: ignore[method-assign]

        self.assertEqual(calls["n"], 1)
        self.assertEqual(result.outcome, "stopped")
        self.assertEqual(result.rounds, 1)
        self.assertIsNone(result.last_status)

    def test_17_poll_stops_on_404_401_400_and_unknown_state(self) -> None:
        client = self.make_client()
        job_id = self.put_job(client)

        not_found = client.poll_job(self.new_job_id())
        self.assertEqual(not_found.outcome, "not_found")
        self.assertEqual(not_found.rounds, 1)
        self.assertEqual(not_found.last_response.status_code, 404)

        unauthorized = self.make_client(token="bad-token").poll_job(job_id)
        self.assertEqual(unauthorized.outcome, "auth_error")
        self.assertEqual(unauthorized.rounds, 1)

        bad_request = client.poll_job("NOT-A-VALID-UUID")
        self.assertEqual(bad_request.outcome, "bad_request")
        self.assertEqual(bad_request.rounds, 1)

        client.api.get_job = lambda target_id: ApiResponse(  # type: ignore[method-assign]
            method="GET", job_id=target_id, url="http://mock", status_code=200, reason="OK",
            body={"job_id": target_id, "result": None},
        )
        unknown = client.poll_job(job_id)
        self.assertEqual(unknown.outcome, "unexpected_state")
        self.assertEqual(unknown.rounds, 1)
        self.assertIn("无法识别", unknown.message)

    def test_18_poll_stop_before_start_sends_no_request(self) -> None:
        client = self.make_client()
        controller = PollController()
        controller.stop()
        result = client.poll_job(self.new_job_id(), controller=controller)
        self.assertEqual(result.outcome, "stopped")
        self.assertEqual(result.rounds, 0)
        self.assertEqual(self.state.records, [])

    # ==================================================================
    # 五、网络异常与配置
    # ==================================================================
    def test_19_server_unavailable_does_not_crash(self) -> None:
        dead_url = f"http://127.0.0.1:{free_port()}"
        client = self.make_client(base_url=dead_url, timeout=0.5)
        job_id = self.new_job_id()

        submit = client.submit_job(job_id, self.make_payload())
        self.assertIsNone(submit.status_code)
        self.assertEqual(submit.error_kind, "connection")  # 连接被拒绝或连接超时均归为无法连接
        self.assertEqual(submit.status_line, "无响应（无法连接判题机）")
        self.assertFalse(submit.ok)
        self.assertIn("无法连接判题机服务", submit.meaning)

        query = client.query_job(job_id)
        self.assertIsNone(query.status_code)
        self.assertEqual(query.error_kind, "connection")
        self.assertIn("无法连接判题机服务", query.meaning)

        events = []
        result = client.poll_job(job_id, max_wait=0.6, on_event=events.append)
        self.assertEqual(result.outcome, "time_limit")
        self.assertGreaterEqual(result.rounds, 1)
        self.assertIsNone(result.last_status)
        self.assertTrue(all(e.kind in ("retry", "time_limit") for e in events))
        self.assertIsNotNone(events[0].response.error_kind)

    def test_20_request_timeout_is_reported_without_exception(self) -> None:
        client = self.make_client(timeout=0.15)
        self.state.latency = 0.45
        response = client.submit_job(self.new_job_id(), self.make_payload())
        self.assertIsNone(response.status_code)
        self.assertEqual(response.error_kind, "timeout")
        self.assertEqual(response.status_line, "无响应（请求超时）")
        self.assertIn("请求超时", response.meaning)
        self.assertFalse(response.ok)

    def test_21_config_defaults_and_env_override(self) -> None:
        cfg = config_module.ClientConfig()
        self.assertEqual(cfg.base_url, "http://127.0.0.1:5001")
        self.assertEqual(cfg.token, "")
        self.assertGreater(cfg.request_timeout, 0)
        self.assertGreater(cfg.poll_interval, 0)

        env_backup = {k: os.environ.get(k) for k in (
            "JUDGE_API_BASE_URL", "JUDGE_API_TOKEN", "JUDGE_API_TIMEOUT", "JUDGE_API_POLL_INTERVAL",
        )}
        try:
            os.environ["JUDGE_API_BASE_URL"] = "http://127.0.0.1:9999/"
            os.environ["JUDGE_API_TOKEN"] = "from-env"
            os.environ["JUDGE_API_TIMEOUT"] = "3.5"
            os.environ["JUDGE_API_POLL_INTERVAL"] = "0.5"
            from_env = config_module.load_config()
            self.assertEqual(from_env.base_url, "http://127.0.0.1:9999")
            self.assertEqual(from_env.token, "from-env")
            self.assertEqual(from_env.request_timeout, 3.5)
            self.assertEqual(from_env.poll_interval, 0.5)

            explicit = config_module.load_config(base_url="http://10.0.0.2:5001", poll_interval=1.5)
            self.assertEqual(explicit.base_url, "http://10.0.0.2:5001")
            self.assertEqual(explicit.poll_interval, 1.5)

            with self.assertRaises(ValueError):
                config_module.load_config(poll_interval=0.01)  # 低于最小轮询间隔
            with self.assertRaises(ValueError):
                config_module.load_config(base_url="ftp://127.0.0.1:5001")
        finally:
            for key, value in env_backup.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    # ==================================================================
    # 六、命令行交互（子进程方式）
    # ==================================================================
    def cli_env(self) -> dict:
        env = os.environ.copy()
        for key in (
            "JUDGE_API_BASE_URL", "JUDGE_API_TOKEN", "JUDGE_API_TIMEOUT",
            "JUDGE_API_POLL_INTERVAL", "JUDGE_API_POLL_MAX_INTERVAL", "JUDGE_API_POLL_MAX_WAIT",
        ):
            env.pop(key, None)
        env.update(
            {
                "JUDGE_API_BASE_URL": self.base_url,
                "JUDGE_API_TOKEN": TOKEN,
                "PYTHONUTF8": "1",
                "PYTHONIOENCODING": "utf-8",
            }
        )
        return env

    def run_cli(self, lines: list[str], *extra_args: str, timeout: float = 60.0) -> subprocess.CompletedProcess:
        command = [
            sys.executable,
            os.path.join(PROJECT_DIR, "client", "judge_client.py"),
            "--poll-interval", "0.2",
            *extra_args,
        ]
        return subprocess.run(
            command,
            input="\n".join(lines) + "\n",
            cwd=PROJECT_DIR,
            env=self.cli_env(),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    def assert_cli_clean(self, proc: subprocess.CompletedProcess) -> str:
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, msg=f"CLI 退出码异常:\n{output}")
        self.assertNotIn("Traceback", output)
        return output

    def test_22_cli_submit_query_poll_flow(self) -> None:
        job_id = self.new_job_id()
        proc = self.run_cli(["1", job_id, "", "", "3", job_id, "4", job_id, "7"])
        output = self.assert_cli_clean(proc)

        self.assertIn("提交 Python3 评测任务", output)
        self.assertIn("HTTP 状态码: 202 Accepted", output)
        self.assertIn("任务已受理并进入队列", output)
        self.assertIn("请求体字段: source_code, metadata, bundle_sha256, bundle_url", output)
        self.assertIn("任务状态: QUEUED", output)
        self.assertIn("RUNNING", output)
        self.assertIn("轮询结束", output)
        self.assertIn("最后已知状态: FINISHED", output)
        self.assertIn('"verdict": "AC"', output)
        self.assertIn("已退出虚拟 HTTP 客户端", output)

        puts = [r for r in self.state.records if r["method"] == "PUT"]
        gets = self.get_records()
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0]["path"], f"/judge_api/jobs/{job_id}")
        self.assertEqual(puts[0]["status"], 202)
        self.assertEqual(len(gets), 3)  # 菜单 3 查询 1 次 + 菜单 4 轮询 2 次（RUNNING → FINISHED）
        self.assertEqual([r["status"] for r in gets], [200, 200, 200])
        self.assertEqual(set(self.state.put_payloads[0].keys()), FIELD_SET)
        self.assertEqual(self.state.put_payloads[0]["metadata"]["language"], "python3")

    def test_23_cli_repeat_submit_gets_200_and_different_content_gets_409(self) -> None:
        job_id = self.new_job_id()
        proc = self.run_cli(["1", job_id, "", "", "5", "6", "7"])
        output = self.assert_cli_clean(proc)

        self.assertIn("HTTP 状态码: 202 Accepted", output)
        self.assertIn("HTTP 状态码: 200 OK", output)
        self.assertIn("幂等重放", output)
        self.assertIn("HTTP 状态码: 409 Conflict", output)
        self.assertIn("拒绝覆盖", output)
        self.assertEqual(len(self.state.jobs), 1)

    def test_24_cli_cpp17_without_previous_job_and_conflict_flow(self) -> None:
        # 先单独验证菜单 2（C++17、自动生成 job_id、内置 C++17 示例）
        proc_cpp = self.run_cli(["2", "", "", "", "7"])
        output_cpp = self.assert_cli_clean(proc_cpp)
        self.assertIn("已自动生成 job_id", output_cpp)
        self.assertIn("提交 C++17 评测任务", output_cpp)
        self.assertIn("HTTP 状态码: 202 Accepted", output_cpp)
        self.assertEqual(len(self.state.jobs), 1)
        self.assertEqual(self.state.put_payloads[0]["metadata"]["language"], "cpp17")
        self.assertIn("#include <iostream>", self.state.put_payloads[0]["source_code"])

        # 菜单 6 在没有“上次任务”时：先提交基准（202），再提交不同内容（409）
        self.state.reset()
        proc_conflict = self.run_cli(["6", "", "", "", "7"])
        output_conflict = self.assert_cli_clean(proc_conflict)
        self.assertIn("已自动生成 job_id", output_conflict)
        self.assertIn("HTTP 状态码: 202 Accepted", output_conflict)
        self.assertIn("HTTP 状态码: 409 Conflict", output_conflict)
        self.assertEqual(len(self.state.jobs), 1)
        self.assertEqual(len(self.state.put_payloads), 2)
        self.assertEqual(set(self.state.put_payloads[0].keys()), FIELD_SET)
        self.assertEqual(set(self.state.put_payloads[1].keys()), FIELD_SET)
        self.assertNotEqual(
            self.state.put_payloads[0]["source_code"],
            self.state.put_payloads[1]["source_code"],
        )
        self.assertEqual(
            self.state.put_payloads[0]["bundle_sha256"],
            self.state.put_payloads[1]["bundle_sha256"],
        )

    def test_25_cli_invalid_input_and_unavailable_server_do_not_crash(self) -> None:
        proc = self.run_cli(["9", "3", "", "7"])
        output = self.assert_cli_clean(proc)
        self.assertIn("无效选择", output)
        self.assertIn("操作未完成", output)

        dead_url = f"http://127.0.0.1:{free_port()}"
        job_id = self.new_job_id()
        proc_dead = self.run_cli(
            ["1", job_id, "", "", "3", job_id, "7"],
            "--base-url", dead_url,
            "--timeout", "0.5",
        )
        output_dead = self.assert_cli_clean(proc_dead)
        self.assertIn("无响应（无法连接判题机）", output_dead)
        self.assertIn("无法连接判题机服务", output_dead)
        self.assertIn("已退出虚拟 HTTP 客户端", output_dead)
        self.assertEqual(self.state.jobs, {})

    def test_26_invalid_job_id_rejected_locally_before_network(self) -> None:
        client = self.make_client()
        for bad_id in ("", "   ", "has space", "line\nbreak"):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(contract.JobIdError):
                    client.submit_job(bad_id, self.make_payload())
                with self.assertRaises(contract.JobIdError):
                    client.query_job(bad_id)
        self.assertEqual(self.state.records, [])


class AcceptanceModeTests(unittest.TestCase):
    """验收脚本三种模式的行为边界：mock 只用桩、live 绝不回退、auto 明确标注回退。"""

    def setUp(self) -> None:
        self.env = os.environ.copy()
        for key in (
            "JUDGE_API_BASE_URL", "JUDGE_API_TOKEN", "JUDGE_API_TIMEOUT",
            "JUDGE_API_POLL_INTERVAL", "JUDGE_API_POLL_MAX_INTERVAL", "JUDGE_API_POLL_MAX_WAIT",
        ):
            self.env.pop(key, None)
        self.env.update({"PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"})

    def run_acceptance(self, *args: str, timeout: float = 90.0) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, os.path.join(PROJECT_DIR, "acceptance.py"), *args],
            cwd=PROJECT_DIR,
            env=self.env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )

    def test_27_live_mode_exits_2_without_falling_back_to_mock(self) -> None:
        dead_url = f"http://127.0.0.1:{free_port()}"
        proc = self.run_acceptance("--mode", "live", "--base-url", dead_url)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 2, msg=output)
        self.assertIn("验收模式: live", output)
        self.assertIn("live 模式不会回退到 Mock", output)
        self.assertNotIn("[PASS]", output)
        self.assertNotIn("验收模式: mock", output)

    def test_28_auto_mode_without_server_falls_back_to_labeled_mock(self) -> None:
        dead_url = f"http://127.0.0.1:{free_port()}"
        proc = self.run_acceptance("--mode", "auto", "--base-url", dead_url)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, msg=output)
        self.assertIn("auto 未检测到可用判题机", output)
        self.assertIn("验收模式: mock", output)
        self.assertIn("非真实判题机", output)
        self.assertIn("FAIL=0", output)

    def test_29_mock_mode_always_uses_stub(self) -> None:
        proc = self.run_acceptance("--mode", "mock")
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, msg=output)
        self.assertIn("验收模式: mock", output)
        self.assertIn("非真实判题机", output)
        self.assertNotIn("验收模式: live", output)

    def test_30_live_mode_runs_against_reachable_service_and_is_labeled_live(self) -> None:
        state = MockJudgeState(token=TOKEN, running_after=1, finish_after=2)
        httpd = create_server("127.0.0.1", 0, state)
        thread = threading.Thread(
            target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
            self.env["JUDGE_API_TOKEN"] = TOKEN
            proc = self.run_acceptance(
                "--mode", "live", "--base-url", base_url, "--poll-timeout", "20"
            )
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)
        output = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 0, msg=output)
        self.assertIn("验收模式: live（真实判题机", output)
        self.assertIn("SKIP=2", output)  # 503 注入与故障轮询在 live 下跳过
        self.assertNotIn("验收模式: mock", output)


if __name__ == "__main__":
    unittest.main(verbosity=2)
