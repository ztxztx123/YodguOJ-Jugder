"""YogduOJ 判题机 · 第 1 步：建表 + PUT/GET + 统一错误体

只做最小可用：
  - PUT /judge_api/jobs/{job_id}  收单 → 202（已存在暂回 200，第 3 步补 409）
  - GET /judge_api/jobs/{job_id}  查单 → 200 / 404
  - 所有错误统一 {"error": {"code", "message"}}

本步还没做：鉴权（第 2 步）、字段校验（第 2 步）、幂等比对（第 3 步）、
状态推进与假 worker（第 4 步）、重启恢复（第 5 步）。
"""

import json
import os
import re
import sqlite3
import sys
import time

from flask import Flask, jsonify, request

app = Flask(__name__)

# 契约 v1.1 §2.2：小写连字符 UUID
JOB_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


def db_file() -> str:
    """数据库文件路径；每次读环境变量，自测可以换成临时库。"""
    return os.environ.get("JUDGE_DB", "judge.db")


def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(db_file())
    conn.row_factory = sqlite3.Row          # 让 row["status"] 能按列名取值
    return conn


def init_db() -> None:
    conn = get_db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            job_id       TEXT PRIMARY KEY,
            raw_body     TEXT NOT NULL,
            fingerprint  TEXT,
            status       TEXT NOT NULL,
            result_json  TEXT,
            created_at   REAL NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()


def error(code: str, message: str, status: int):
    """统一错误响应体：契约 v1.1 §2.5"""
    return jsonify({"error": {"code": code, "message": message}}), status


# ---------------------------------------------------------------- 接口

@app.put("/judge_api/jobs/<job_id>")
def put_job(job_id: str):
    if not JOB_ID_RE.match(job_id):
        return error("INVALID_JOB_ID", "job_id must be a lowercase UUID", 400)

    raw = request.get_data(as_text=True)

    # 第 1 步只检查“是不是合法 JSON 对象”；字段校验在第 2 步
    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return error("INVALID_BODY", "request body must be valid JSON", 400)
    if not isinstance(body, dict):
        return error("INVALID_BODY", "request body must be a JSON object", 400)

    conn = get_db()
    try:
        row = conn.execute(
            "SELECT job_id, status FROM jobs WHERE job_id = ?", (job_id,)
        ).fetchone()

        if row is not None:
            # 第 3 步这里要补指纹比对：同内容 200，不同内容 409
            return jsonify({"job_id": job_id, "status": row["status"], "result": None}), 200

        conn.execute(
            "INSERT INTO jobs (job_id, raw_body, status, created_at) VALUES (?, ?, ?, ?)",
            (job_id, raw, "QUEUED", time.time()),
        )
        conn.commit()
    finally:
        conn.close()

    return jsonify({"job_id": job_id, "status": "QUEUED", "result": None}), 202


@app.get("/judge_api/jobs/<job_id>")
def get_job(job_id: str):
    if not JOB_ID_RE.match(job_id):
        return error("INVALID_JOB_ID", "job_id must be a lowercase UUID", 400)

    conn = get_db()
    try:
        row = conn.execute(
            "SELECT job_id, status, result_json FROM jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
    finally:
        conn.close()

    if row is None:
        return error("NOT_FOUND", "job not found", 404)

    result = json.loads(row["result_json"]) if row["result_json"] else None
    return jsonify({"job_id": row["job_id"], "status": row["status"], "result": result}), 200


# 非业务路由的错误也回统一错误体，别让 Flask 回 HTML
@app.errorhandler(404)
def handle_404(_exc):
    return error("NOT_FOUND", "route not found", 404)


@app.errorhandler(405)
def handle_405(_exc):
    return error("METHOD_NOT_ALLOWED", "method not allowed", 405)


@app.errorhandler(500)
def handle_500(_exc):
    return error("INTERNAL_ERROR", "internal server error", 500)


# ---------------------------------------------------------------- 自测（临时，不是验收）

SAMPLE = {
    "source_code": "a, b = map(int, input().split())\nprint(a + b)\n",
    "metadata": {"language": "python3"},
    "bundle_sha256": "0123456789abcdef" * 4,
    "bundle_url": "https://web.example.test/judge-bundles/aplusb/1.zip",
}
JOB1 = "4d2142c9-4e21-4b48-9d7a-f97582585cc9"
JOB2 = "11111111-2222-4333-8444-555555555555"


def selftest() -> None:
    import shutil
    import tempfile

    tmp = tempfile.mkdtemp(prefix="judge-selftest-")
    os.environ["JUDGE_DB"] = os.path.join(tmp, "judge.db")
    init_db()
    client = app.test_client()

    passed = failed = 0

    def check(name, cond, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"[绿] {name}")
        else:
            failed += 1
            print(f"[红] {name} {detail}")

    r = client.put(f"/judge_api/jobs/{JOB1}", data=json.dumps(SAMPLE), content_type="application/json")
    b = r.get_json()
    check("T1 首次 PUT → 202 QUEUED", r.status_code == 202 and b.get("status") == "QUEUED" and b.get("result") is None, f"得到 {r.status_code} {b}")

    r = client.get(f"/judge_api/jobs/{JOB1}")
    b = r.get_json()
    check("T2 GET 同 ID → 200 QUEUED", r.status_code == 200 and b.get("status") == "QUEUED", f"得到 {r.status_code} {b}")

    r = client.get(f"/judge_api/jobs/{JOB2}")
    b = r.get_json()
    check("T3 GET 不存在 → 404 统一错误体", r.status_code == 404 and b["error"]["code"] == "NOT_FOUND" and "message" in b["error"], f"得到 {r.status_code} {b}")

    r = client.put("/judge_api/jobs/abc", data=json.dumps(SAMPLE), content_type="application/json")
    b = r.get_json()
    check("T4 非法 job_id → 400 INVALID_JOB_ID", r.status_code == 400 and b["error"]["code"] == "INVALID_JOB_ID", f"得到 {r.status_code} {b}")

    r = client.put(f"/judge_api/jobs/{JOB2}", data="{not json", content_type="application/json")
    b = r.get_json()
    check("T5 非法 JSON → 400 INVALID_BODY", r.status_code == 400 and b["error"]["code"] == "INVALID_BODY", f"得到 {r.status_code} {b}")

    r = client.put(f"/judge_api/jobs/{JOB2}", data="[1,2,3]", content_type="application/json")
    b = r.get_json()
    check("T6 JSON 非对象 → 400 INVALID_BODY", r.status_code == 400 and b["error"]["code"] == "INVALID_BODY", f"得到 {r.status_code} {b}")

    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n通过 {passed} 项，失败 {failed} 项")
    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        init_db()
        app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5001")))
else:
    init_db()
