"""YogduOJ 判题机 · 第 2 步：鉴权 + 四字段校验

在「第 1 步：建表 + PUT/GET + 统一错误体」基础上加：
  - 所有接口都要带 Authorization: Bearer <令牌>，缺了或错了 → 401
  - PUT 的四个字段必须齐全、类型正确、language 在枚举内、sha 是 64 位小写 hex → 否则 400
  - 未知字段忽略（契约 §2.2 实现建议）；metadata 里除 language 外的字段本期不校验

本步还没做：幂等比对 409（第 3 步）、状态推进与假 worker（第 4 步）、重启恢复（第 5 步）。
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

# 契约 v1.1 §2.2：首版只支持这两种语言
LANGUAGES = {"python3", "cpp17"}

# 题包 SHA-256：64 位小写十六进制
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def db_file() -> str:
    """数据库文件路径；每次读环境变量，自测可以换成临时库。"""
    return os.environ.get("JUDGE_DB", "judge.db")


def service_token() -> str:
    """服务令牌；没有设置环境变量 JUDGE_TOKEN 时用本地开发默认值。"""
    return os.environ.get("JUDGE_TOKEN", "dev-token")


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


# ---------------------------------------------------------------- 鉴权与校验

def check_auth():
    """检查 Authorization 头。通过返回 None，否则返回 401 响应。"""
    header = request.headers.get("Authorization", "")
    prefix = "Bearer "
    if not header.startswith(prefix):
        return error("UNAUTHORIZED", "missing or malformed Authorization header", 401)
    if header[len(prefix):].strip() != service_token():
        return error("UNAUTHORIZED", "invalid service token", 401)
    return None


def validate_job_body(body: dict) -> str | None:
    """校验请求体四个字段。通过返回 None，否则返回错误说明（调用方回 400）。"""
    # 1) source_code：必须存在、是字符串、不是空白
    if "source_code" not in body:
        return "missing field: source_code"
    if not isinstance(body["source_code"], str):
        return "source_code must be a string"
    if body["source_code"].strip() == "":
        return "source_code must not be empty"

    # 2) metadata：必须是对象，且 metadata.language 在白名单内
    if "metadata" not in body:
        return "missing field: metadata"
    if not isinstance(body["metadata"], dict):
        return "metadata must be an object"
    if "language" not in body["metadata"]:
        return "missing field: metadata.language"
    language = body["metadata"]["language"]
    if not isinstance(language, str) or language not in LANGUAGES:
        return "metadata.language must be one of: cpp17, python3"

    # 3) bundle_sha256：64 位小写十六进制
    if "bundle_sha256" not in body:
        return "missing field: bundle_sha256"
    sha = body["bundle_sha256"]
    if not isinstance(sha, str) or not SHA256_RE.match(sha):
        return "bundle_sha256 must be 64 lowercase hex characters"

    # 4) bundle_url：非空字符串
    if "bundle_url" not in body:
        return "missing field: bundle_url"
    if not isinstance(body["bundle_url"], str) or body["bundle_url"] == "":
        return "bundle_url must be a non-empty string"

    return None


# ---------------------------------------------------------------- 接口

@app.put("/judge_api/jobs/<job_id>")
def put_job(job_id: str):
    denied = check_auth()
    if denied is not None:
        return denied

    if not JOB_ID_RE.match(job_id):
        return error("INVALID_JOB_ID", "job_id must be a lowercase UUID", 400)

    raw = request.get_data(as_text=True)

    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return error("INVALID_BODY", "request body must be valid JSON", 400)
    if not isinstance(body, dict):
        return error("INVALID_BODY", "request body must be a JSON object", 400)

    problem = validate_job_body(body)
    if problem is not None:
        return error("INVALID_FIELD", problem, 400)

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
    denied = check_auth()
    if denied is not None:
        return denied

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
JOB3 = "22222222-3333-4444-8555-666666666666"


def selftest() -> None:
    import shutil
    import tempfile

    tmp = tempfile.mkdtemp(prefix="judge-selftest-")
    os.environ["JUDGE_DB"] = os.path.join(tmp, "judge.db")
    os.environ["JUDGE_TOKEN"] = "dev-token"
    init_db()
    client = app.test_client()
    auth = {"Authorization": "Bearer dev-token"}

    passed = failed = 0

    def check(name, cond, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
            print(f"[绿] {name}")
        else:
            failed += 1
            print(f"[红] {name} {detail}")

    # ---- 鉴权 ----
    r = client.put(f"/judge_api/jobs/{JOB1}", data=json.dumps(SAMPLE), content_type="application/json")
    b = r.get_json()
    check("T1 PUT 不带令牌 → 401", r.status_code == 401 and b["error"]["code"] == "UNAUTHORIZED", f"得到 {r.status_code} {b}")

    r = client.put(f"/judge_api/jobs/{JOB1}", data=json.dumps(SAMPLE), content_type="application/json",
                   headers={"Authorization": "Bearer wrong-token"})
    b = r.get_json()
    check("T2 PUT 令牌错误 → 401", r.status_code == 401 and b["error"]["code"] == "UNAUTHORIZED", f"得到 {r.status_code} {b}")

    r = client.get(f"/judge_api/jobs/{JOB1}")
    check("T3 GET 不带令牌 → 401", r.status_code == 401, f"得到 {r.status_code}")

    r = client.get(f"/judge_api/jobs/{JOB1}", headers={"Authorization": "Basic abc"})
    check("T4 不是 Bearer 格式 → 401", r.status_code == 401, f"得到 {r.status_code}")

    # ---- 正常 PUT / GET ----
    r = client.put(f"/judge_api/jobs/{JOB1}", data=json.dumps(SAMPLE), content_type="application/json", headers=auth)
    b = r.get_json()
    check("T5 首次 PUT → 202 QUEUED", r.status_code == 202 and b.get("status") == "QUEUED" and b.get("result") is None, f"得到 {r.status_code} {b}")

    r = client.get(f"/judge_api/jobs/{JOB1}", headers=auth)
    b = r.get_json()
    check("T6 GET 同 ID → 200 QUEUED", r.status_code == 200 and b.get("status") == "QUEUED", f"得到 {r.status_code} {b}")

    r = client.get(f"/judge_api/jobs/{JOB2}", headers=auth)
    b = r.get_json()
    check("T7 GET 不存在 → 404 统一错误体", r.status_code == 404 and b["error"]["code"] == "NOT_FOUND" and "message" in b["error"], f"得到 {r.status_code} {b}")

    # ---- job_id / JSON 格式 ----
    r = client.put("/judge_api/jobs/abc", data=json.dumps(SAMPLE), content_type="application/json", headers=auth)
    b = r.get_json()
    check("T8 非法 job_id → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_JOB_ID", f"得到 {r.status_code} {b}")

    r = client.put(f"/judge_api/jobs/{JOB2}", data="{not json", content_type="application/json", headers=auth)
    b = r.get_json()
    check("T9 非法 JSON → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_BODY", f"得到 {r.status_code} {b}")

    r = client.put(f"/judge_api/jobs/{JOB2}", data="[1,2,3]", content_type="application/json", headers=auth)
    b = r.get_json()
    check("T10 JSON 非对象 → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_BODY", f"得到 {r.status_code} {b}")

    # ---- 四字段校验 ----
    r = client.put(f"/judge_api/jobs/{JOB2}", data=json.dumps({k: v for k, v in SAMPLE.items() if k != "source_code"}),
                   content_type="application/json", headers=auth)
    b = r.get_json()
    check("T11 缺 source_code → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_FIELD", f"得到 {r.status_code} {b}")

    r = client.put(f"/judge_api/jobs/{JOB2}", data=json.dumps({**SAMPLE, "metadata": {}}),
                   content_type="application/json", headers=auth)
    b = r.get_json()
    check("T12 缺 metadata.language → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_FIELD", f"得到 {r.status_code} {b}")

    r = client.put(f"/judge_api/jobs/{JOB2}", data=json.dumps({**SAMPLE, "metadata": {"language": "java"}}),
                   content_type="application/json", headers=auth)
    b = r.get_json()
    check("T13 非法 language → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_FIELD", f"得到 {r.status_code} {b}")

    r = client.put(f"/judge_api/jobs/{JOB2}", data=json.dumps({**SAMPLE, "bundle_sha256": "abc123"}),
                   content_type="application/json", headers=auth)
    b = r.get_json()
    check("T14 非法 bundle_sha256 → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_FIELD", f"得到 {r.status_code} {b}")

    r = client.put(f"/judge_api/jobs/{JOB2}", data=json.dumps({**SAMPLE, "bundle_sha256": "A" * 64}),
                   content_type="application/json", headers=auth)
    b = r.get_json()
    check("T15 sha 大写也算非法 → 400", r.status_code == 400, f"得到 {r.status_code} {b}")

    r = client.put(f"/judge_api/jobs/{JOB2}", data=json.dumps({**SAMPLE, "source_code": 123}),
                   content_type="application/json", headers=auth)
    b = r.get_json()
    check("T16 source_code 不是字符串 → 400", r.status_code == 400, f"得到 {r.status_code} {b}")

    # ---- 未知字段忽略 ----
    r = client.put(f"/judge_api/jobs/{JOB3}", data=json.dumps({**SAMPLE, "extra": "ignored"}),
                   content_type="application/json", headers=auth)
    b = r.get_json()
    check("T17 多余字段被忽略，仍 202", r.status_code == 202, f"得到 {r.status_code} {b}")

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
