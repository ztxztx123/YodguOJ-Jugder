"""状态机、假 worker、重启恢复与执行层接缝（原 T27–T43）。"""

import time

import app as judge_app
from tests.support import EXPECTED_AC_RESULT, JOB5, JOB6, SAMPLE, JudgeTestCase


class TestWorkerAndRecovery(JudgeTestCase):
    # ------------------------------------------------------------ 状态机

    def test_cannot_skip_queued_to_finished(self):
        self.assertFalse(judge_app.can_transition("QUEUED", "FINISHED"))

    def test_finished_cannot_go_back_to_running(self):
        self.assertFalse(judge_app.can_transition("FINISHED", "RUNNING"))

    def test_normal_flow_running_cannot_go_back_to_queued(self):
        self.assertFalse(
            judge_app.can_transition("RUNNING", "QUEUED"),
            "状态表把 RUNNING→QUEUED 放开了，worker 可能会乱退",
        )

    # ------------------------------------------------------------ 假 worker 流程

    def test_worker_progresses_queued_running_finished(self):
        r = self.put(JOB5, SAMPLE)
        self.assertEqual(r.status_code, 202)
        self.assertEqual(r.get_json().get("status"), "QUEUED")

        seen = ["QUEUED"]
        final_body = None
        worker, stop_event = judge_app.start_worker(work_seconds=0.3, idle_seconds=0.01)
        try:
            deadline = time.time() + 5
            while time.time() < deadline:
                b = self.get(JOB5).get_json()
                status = b.get("status")
                if seen[-1] != status:
                    seen.append(status)
                if status == "FINISHED":
                    final_body = b
                    break
                time.sleep(0.02)
        finally:
            stop_event.set()
            worker.join(timeout=2)

        self.assertIsNotNone(final_body, f"实际经过：{seen}")
        self.assertEqual(seen[:2], ["QUEUED", "RUNNING"], f"实际经过：{seen}")
        self.assertEqual(seen[-1], "FINISHED", f"实际经过：{seen}")

    def test_finished_result_shape(self):
        self.put(JOB5, SAMPLE)
        final_body, _ = self.finish_job_with_worker(JOB5)
        self.assertIsNotNone(final_body)
        result = final_body.get("result")
        self.assertEqual(result, EXPECTED_AC_RESULT)
        self.assertEqual(set(result.keys()), {"verdict", "diagnostics"})
        self.assertEqual(set(result["diagnostics"].keys()), {"compile_log", "runtime_error"})

    def test_finished_job_get_and_idempotent_put(self):
        self.put(JOB5, SAMPLE)
        final_body, _ = self.finish_job_with_worker(JOB5)
        self.assertIsNotNone(final_body)

        r = self.get(JOB5)
        b = r.get_json()
        self.assertEqual(r.status_code, 200, f"得到 {r.status_code} {b}")
        self.assertEqual(b.get("status"), "FINISHED")
        self.assertEqual(b.get("result"), EXPECTED_AC_RESULT)

        r = self.put(JOB5, SAMPLE)
        b = r.get_json()
        self.assertEqual(r.status_code, 200, f"得到 {r.status_code} {b}")
        self.assertEqual(b.get("status"), "FINISHED")
        self.assertEqual(b.get("result"), EXPECTED_AC_RESULT)

    # ------------------------------------------------------------ 重启恢复

    def test_startup_recovery_resets_stale_running_to_queued(self):
        r = self.put(JOB6, SAMPLE)
        self.assertEqual(r.status_code, 202, f"得到 {r.status_code}")

        self.mark_running(JOB6)
        self.assertEqual(self.get(JOB6).get_json().get("status"), "RUNNING")

        n_recovered = judge_app.recover_on_startup()
        self.assertEqual(n_recovered, 1, f"恢复 {n_recovered} 条")
        self.assertEqual(self.get(JOB6).get_json().get("status"), "QUEUED")
        self.assertEqual(judge_app.recover_on_startup(), 0)

    def test_recovery_leaves_finished_jobs_untouched(self):
        self.put(JOB5, SAMPLE)
        final_body, _ = self.finish_job_with_worker(JOB5)
        self.assertIsNotNone(final_body)

        self.put(JOB6, SAMPLE)
        self.mark_running(JOB6)
        self.assertEqual(judge_app.recover_on_startup(), 1)

        b = self.get(JOB5).get_json()
        self.assertEqual(b.get("status"), "FINISHED")
        self.assertEqual(b.get("result"), EXPECTED_AC_RESULT)

    def test_recovered_job_processed_to_finished_by_new_worker(self):
        self.put(JOB6, SAMPLE)
        self.mark_running(JOB6)
        self.assertEqual(judge_app.recover_on_startup(), 1)

        final_body, _ = self.finish_job_with_worker(JOB6, work_seconds=0.1)
        self.assertIsNotNone(final_body)
        self.assertEqual(final_body.get("result"), EXPECTED_AC_RESULT)

    # ------------------------------------------------------------ 执行层接缝

    def test_judge_seam_returns_contract_shape(self):
        self.assertEqual(judge_app.judge({"job_id": JOB5}), EXPECTED_AC_RESULT)
