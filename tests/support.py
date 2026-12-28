"""测试公共装置：临时数据库、测试样例、常用 job_id 和请求助手。"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

# 让 tests/ 里的模块可以直接导入项目根目录的 app.py
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app as judge_app  # noqa: E402  （设置好 sys.path 后再导入）


# ---------------------------------------------------------------- 测试样例与常量

SAMPLE = {
    "source_code": "a, b = map(int, input().split())\nprint(a + b)\n",
    "metadata": {"language": "python3"},
    "bundle_sha256": "0123456789abcdef" * 4,
    "bundle_url": "https://web.example.test/judge-bundles/aplusb/1.zip",
}

# 每个测试类/方法都用固定 UUID，方便对照失败信息排查
JOB1 = "4d2142c9-4e21-4b48-9d7a-f97582585cc9"
JOB2 = "11111111-2222-4333-8444-555555555555"
JOB3 = "22222222-3333-4444-8555-666666666666"
JOB4 = "33333333-4444-4555-8666-777777777777"
JOB5 = "55555555-6666-4777-8888-999999999999"
JOB6 = "66666666-7777-4888-8999-aaaaaaaaaaaa"

AUTH = {"Authorization": "Bearer dev-token"}

EXPECTED_AC_RESULT = {
    "verdict": "AC",
    "diagnostics": {"compile_log": None, "runtime_error": None},
}


class JudgeTestCase(unittest.TestCase):
    """每个用例一个临时数据库，互不影响；结束后自动清理环境变量与目录。"""

    def setUp(self):
        self.tmpdir = tempfile.mkdtemp(prefix="judge-tests-")
        self._old_env = {
            key: os.environ.get(key)
            for key in ("JUDGE_CONFIG", "JUDGE_DB", "JUDGE_TOKEN")
        }
        # 每个用例写一份自己的 config.json，并清掉可能干扰的环境变量覆盖
        self.db_path = os.path.join(self.tmpdir, "judge.db")
        self.config_path = os.path.join(self.tmpdir, "config.json")
        Path(self.config_path).write_text(
            json.dumps(
                {
                    "host": "127.0.0.1",
                    "port": 5099,
                    "database_path": self.db_path,
                    "service_token": "dev-token",
                    "worker": {"work_seconds": 0.1, "idle_seconds": 0.01},
                }
            ),
            encoding="utf-8",
        )
        os.environ["JUDGE_CONFIG"] = self.config_path
        os.environ.pop("JUDGE_DB", None)
        os.environ.pop("JUDGE_TOKEN", None)
        judge_app.init_db()
        self.client = judge_app.app.test_client()

    def tearDown(self):
        for key, old_value in self._old_env.items():
            if old_value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old_value
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    # ------------------------------------------------------------ 请求助手

    def put(self, job_id, payload=None, *, raw_text=None, headers=None, client=None):
        """发 PUT。headers=None 用默认 Bearer；传 {} 表示故意不带鉴权头。"""
        if raw_text is None:
            raw_text = json.dumps(payload)
        if headers is None:
            headers = AUTH
        return (client or self.client).put(
            f"/judge_api/jobs/{job_id}",
            data=raw_text,
            content_type="application/json",
            headers=headers,
        )

    def get(self, job_id, headers=None, client=None):
        if headers is None:
            headers = AUTH
        return (client or self.client).get(f"/judge_api/jobs/{job_id}", headers=headers)

    # ------------------------------------------------------------ worker 助手

    def finish_job_with_worker(self, job_id, work_seconds=0.15, timeout=5.0):
        """起一个假 worker 把已有任务跑到 FINISHED，返回 (最终 GET body, 状态变化序列)。"""
        thread, stop_event = judge_app.start_worker(
            work_seconds=work_seconds, idle_seconds=0.01
        )
        seen = []
        final_body = None
        try:
            deadline = time.time() + timeout
            while time.time() < deadline:
                body = self.get(job_id).get_json()
                status = body.get("status")
                if not seen or seen[-1] != status:
                    seen.append(status)
                if status == "FINISHED":
                    final_body = body
                    break
                time.sleep(0.02)
        finally:
            stop_event.set()
            thread.join(timeout=2)

        return final_body, seen

    def mark_running(self, job_id):
        """直接改库，模拟「任务正在 RUNNING 时进程被杀」。"""
        conn = judge_app.get_db()
        try:
            conn.execute("UPDATE jobs SET status = 'RUNNING' WHERE job_id = ?", (job_id,))
            conn.commit()
        finally:
            conn.close()
