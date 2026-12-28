"""鉴权、格式与四字段校验（原 T1–T17）。"""

from tests.support import JOB1, JOB2, JOB3, SAMPLE, JudgeTestCase


class TestAuthAndInput(JudgeTestCase):
    # ------------------------------------------------------------ 鉴权

    def test_put_without_token_401(self):
        r = self.put(JOB1, SAMPLE, headers={})
        b = r.get_json()
        self.assertEqual(r.status_code, 401, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "UNAUTHORIZED")

    def test_put_with_wrong_token_401(self):
        r = self.put(JOB1, SAMPLE, headers={"Authorization": "Bearer wrong-token"})
        b = r.get_json()
        self.assertEqual(r.status_code, 401, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "UNAUTHORIZED")

    def test_get_without_token_401(self):
        r = self.get(JOB1, headers={})
        self.assertEqual(r.status_code, 401, f"得到 {r.status_code}")

    def test_non_bearer_header_401(self):
        r = self.get(JOB1, headers={"Authorization": "Basic abc"})
        self.assertEqual(r.status_code, 401, f"得到 {r.status_code}")

    # ------------------------------------------------------------ 正常 PUT / GET

    def test_first_put_returns_202_queued(self):
        r = self.put(JOB1, SAMPLE)
        b = r.get_json()
        self.assertEqual(r.status_code, 202, f"得到 {r.status_code} {b}")
        self.assertEqual(b.get("status"), "QUEUED")
        self.assertIsNone(b.get("result"))

    def test_get_existing_job_returns_queued(self):
        self.put(JOB1, SAMPLE)
        r = self.get(JOB1)
        b = r.get_json()
        self.assertEqual(r.status_code, 200, f"得到 {r.status_code} {b}")
        self.assertEqual(b.get("status"), "QUEUED")

    def test_get_missing_job_404(self):
        r = self.get(JOB2)
        b = r.get_json()
        self.assertEqual(r.status_code, 404, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "NOT_FOUND")
        self.assertIn("message", b["error"])

    # ------------------------------------------------------------ job_id / JSON 格式

    def test_invalid_job_id_400(self):
        r = self.put("abc", SAMPLE)
        b = r.get_json()
        self.assertEqual(r.status_code, 400, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "INVALID_JOB_ID")

    def test_invalid_json_400(self):
        r = self.put(JOB2, raw_text="{not json")
        b = r.get_json()
        self.assertEqual(r.status_code, 400, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "INVALID_BODY")

    def test_json_not_object_400(self):
        r = self.put(JOB2, raw_text="[1,2,3]")
        b = r.get_json()
        self.assertEqual(r.status_code, 400, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "INVALID_BODY")

    # ------------------------------------------------------------ 四字段校验

    def test_missing_source_code_400(self):
        payload = {k: v for k, v in SAMPLE.items() if k != "source_code"}
        r = self.put(JOB2, payload)
        b = r.get_json()
        self.assertEqual(r.status_code, 400, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "INVALID_FIELD")

    def test_missing_metadata_language_400(self):
        r = self.put(JOB2, {**SAMPLE, "metadata": {}})
        b = r.get_json()
        self.assertEqual(r.status_code, 400, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "INVALID_FIELD")

    def test_invalid_language_400(self):
        r = self.put(JOB2, {**SAMPLE, "metadata": {"language": "java"}})
        b = r.get_json()
        self.assertEqual(r.status_code, 400, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "INVALID_FIELD")

    def test_invalid_bundle_sha256_400(self):
        r = self.put(JOB2, {**SAMPLE, "bundle_sha256": "abc123"})
        b = r.get_json()
        self.assertEqual(r.status_code, 400, f"得到 {r.status_code} {b}")
        self.assertEqual(b["error"]["code"], "INVALID_FIELD")

    def test_uppercase_bundle_sha256_400(self):
        r = self.put(JOB2, {**SAMPLE, "bundle_sha256": "A" * 64})
        b = r.get_json()
        self.assertEqual(r.status_code, 400, f"得到 {r.status_code} {b}")

    def test_source_code_not_string_400(self):
        r = self.put(JOB2, {**SAMPLE, "source_code": 123})
        b = r.get_json()
        self.assertEqual(r.status_code, 400, f"得到 {r.status_code} {b}")

    def test_extra_top_level_field_ignored(self):
        r = self.put(JOB3, {**SAMPLE, "extra": "ignored"})
        b = r.get_json()
        self.assertEqual(r.status_code, 202, f"得到 {r.status_code} {b}")
