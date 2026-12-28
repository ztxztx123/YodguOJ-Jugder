"""503 出口：数据库不可用 / 被锁 / 内部异常兜底（原 T44–T49）。"""

import os
import sqlite3
from contextlib import contextmanager

import app as judge_app
from tests.support import EXPECTED_AC_RESULT, JOB1, JOB5, SAMPLE, JudgeTestCase


class LockedConn:
    """模拟 SQLite 被锁：execute 抛 OperationalError。"""

    def execute(self, *args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    def commit(self):
        pass

    def close(self):
        pass


@contextmanager
def patched_get_db(fake):
    original = judge_app.get_db
    judge_app.get_db = fake
    try:
        yield
    finally:
        judge_app.get_db = original


class TestServiceUnavailable(JudgeTestCase):
    def test_put_returns_503_when_database_unavailable(self):
        # JUDGE_DB 指向一个目录，SQLite 打不开
        os.environ["JUDGE_DB"] = self.tmpdir
        try:
            r = self.put(JOB1, SAMPLE)
        finally:
            os.environ.pop("JUDGE_DB", None)
        b = r.get_json()
        self.assertEqual(r.status_code, 503, f"得到 {r.status_code} {b}")
        self.assertEqual(set(b.keys()), {"error"})
        self.assertEqual(b["error"]["code"], "SERVICE_UNAVAILABLE")
        self.assertIsInstance(b["error"]["message"], str)

    def test_get_returns_503_when_database_unavailable(self):
        os.environ["JUDGE_DB"] = self.tmpdir
        try:
            r = self.get(JOB1)
        finally:
            os.environ.pop("JUDGE_DB", None)
        b = r.get_json()
        self.assertEqual(r.status_code, 503, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "SERVICE_UNAVAILABLE")

    def test_put_returns_503_when_database_locked(self):
        with patched_get_db(lambda: LockedConn()):
            r = self.put(JOB1, SAMPLE)
        b = r.get_json()
        self.assertEqual(r.status_code, 503, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "SERVICE_UNAVAILABLE")

    def test_get_returns_503_when_database_locked(self):
        with patched_get_db(lambda: LockedConn()):
            r = self.get(JOB1)
        b = r.get_json()
        self.assertEqual(r.status_code, 503, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "SERVICE_UNAVAILABLE")

    def test_unexpected_exception_falls_back_to_503(self):
        def broken_get_db():
            raise RuntimeError("boom")

        with patched_get_db(broken_get_db):
            r = self.put(JOB1, SAMPLE)
        b = r.get_json()
        self.assertEqual(r.status_code, 503, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "SERVICE_UNAVAILABLE")

    def test_normal_path_unaffected_after_503_conditions(self):
        self.put(JOB5, SAMPLE)
        final_body, _ = self.finish_job_with_worker(JOB5)
        self.assertIsNotNone(final_body)

        def broken_get_db():
            raise RuntimeError("boom")

        with patched_get_db(broken_get_db):
            r = self.put(JOB1, SAMPLE)
            self.assertEqual(r.status_code, 503)

        r = self.get(JOB5)
        b = r.get_json()
        self.assertEqual(r.status_code, 200, f"得到 {r.status_code} {b}")
        self.assertEqual(b.get("status"), "FINISHED")
        self.assertEqual(b.get("result"), EXPECTED_AC_RESULT)
