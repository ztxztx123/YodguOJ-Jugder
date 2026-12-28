"""幂等指纹：同 ID 同内容 / 内容变化 / 并发（原 T18–T26）。"""

import json
import threading

import app as judge_app
from tests.support import AUTH, JOB1, JOB4, SAMPLE, JudgeTestCase


class TestIdempotency(JudgeTestCase):
    def test_same_id_same_content_returns_200(self):
        self.put(JOB1, SAMPLE)
        r = self.put(JOB1, SAMPLE)
        b = r.get_json()
        self.assertEqual(r.status_code, 200, f"得到 {r.status_code} {b}")
        self.assertEqual(b.get("status"), "QUEUED")

    def test_reordered_keys_whitespace_unknown_field_still_200(self):
        self.put(JOB1, SAMPLE)
        reordered_text = json.dumps(
            {
                "bundle_url": SAMPLE["bundle_url"],
                "bundle_sha256": SAMPLE["bundle_sha256"],
                "extra_unknown": "xyz",          # 顶层未知字段：忽略，不算内容
                "metadata": {"language": "python3"},
                "source_code": SAMPLE["source_code"],
            },
            indent=4,                            # 多了换行和缩进
            ensure_ascii=False,
        )
        r = self.put(JOB1, raw_text=reordered_text)
        b = r.get_json()
        self.assertEqual(r.status_code, 200, f"得到 {r.status_code} {b}")

    def test_changed_source_code_409(self):
        self.put(JOB1, SAMPLE)
        changed_code = {**SAMPLE, "source_code": SAMPLE["source_code"].replace("print", "print ")}
        r = self.put(JOB1, changed_code)
        b = r.get_json()
        self.assertEqual(r.status_code, 409, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "JOB_CONFLICT")

    def test_conflict_keeps_original_state(self):
        self.put(JOB1, SAMPLE)
        self.put(JOB1, {**SAMPLE, "source_code": "print('changed')\n"})
        r = self.get(JOB1)
        b = r.get_json()
        self.assertEqual(r.status_code, 200, f"得到 {r.status_code} {b}")
        self.assertEqual(b.get("status"), "QUEUED")

    def test_changed_metadata_language_409(self):
        self.put(JOB1, SAMPLE)
        r = self.put(JOB1, {**SAMPLE, "metadata": {"language": "cpp17"}})
        b = r.get_json()
        self.assertEqual(r.status_code, 409, f"得到 {r.status_code} {b}")

    def test_concurrent_same_payload_creates_one_job(self):
        results = []
        lock = threading.Lock()

        def worker():
            c = judge_app.app.test_client()
            resp = self.put(JOB4, SAMPLE, client=c)
            with lock:
                results.append(resp.status_code)

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        n202 = results.count(202)
        n200 = results.count(200)
        n409 = results.count(409)
        self.assertEqual(
            (n202, n200, n409, len(results)),
            (1, 19, 0, 20),
            f"得到 {n202}/{n200}/{n409}，全部 {sorted(results)}",
        )

        conn = judge_app.get_db()
        try:
            count4 = conn.execute(
                "SELECT COUNT(*) AS c FROM jobs WHERE job_id = ?", (JOB4,)
            ).fetchone()["c"]
        finally:
            conn.close()
        self.assertEqual(count4, 1, f"实际 {count4} 条")

    def test_conflict_does_not_overwrite_raw_body(self):
        self.put(JOB1, SAMPLE)
        r = self.put(JOB1, {**SAMPLE, "source_code": "print('changed')\n"})
        self.assertEqual(r.status_code, 409)

        conn = judge_app.get_db()
        try:
            row = conn.execute(
                "SELECT raw_body FROM jobs WHERE job_id = ?", (JOB1,)
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["raw_body"], json.dumps(SAMPLE), "原 raw_body 被改了")

    def test_metadata_extra_field_counts_as_change_409(self):
        self.put(JOB1, SAMPLE)
        r = self.put(JOB1, {**SAMPLE, "metadata": {"language": "python3", "extra_meta": 1}})
        b = r.get_json()
        self.assertEqual(r.status_code, 409, f"得到 {r.status_code} {b}")
