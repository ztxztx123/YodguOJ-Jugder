"""YogduOJ 判题机 · 接单服务（HTTP 接口层）

判题机对外的「前台」：网站通过 HTTP 发任务、查进度；本文件负责收单、鉴权、
字段校验、幂等、SQLite 持久化、状态机推进和重启恢复。真实编译/执行/比对
不在本文件内，目前由固定返回 AC 的假 worker 代替。

接口（契约见 CONTRACT.md v1.1）：
  PUT  /judge_api/jobs/<job_id>   发单：首次 202；同 ID 同内容 200；同 ID 不同内容 409
  GET  /judge_api/jobs/<job_id>   查单：200 返回 status 与 result；查无此单 404
  鉴权：Authorization: Bearer <JUDGE_TOKEN>（默认 dev-token）

任务状态：QUEUED → RUNNING → FINISHED（不可跳级、不可回退）
结果结构：{"verdict": "AC"|"WA"|..., "diagnostics": {"compile_log", "runtime_error"}}
持久化：SQLite 文件 judge.db（可用 JUDGE_DB 覆盖；已由 .gitignore 排除）
后台 worker：每约 1 秒完成一条任务，固定结果 AC；将来接入真实执行器时替换该环节
重启恢复：启动时把残留的 RUNNING 刷回 QUEUED，避免任务永久卡住

运行：
  python app.py            启动服务，监听 127.0.0.1:5001
  python app.py --selftest 跑内置自测（43 项），全绿退出码 0

环境变量：
  JUDGE_DB     数据库路径，默认 judge.db
  JUDGE_TOKEN  服务令牌，默认 dev-token
  PORT         监听端口，默认 5001
"""

import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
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
    # timeout=30：并发写时如果数据库被别人锁着，最多等 30 秒而不是立刻报错
    conn = sqlite3.connect(db_file(), timeout=30)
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


def result_of(row) -> dict | None:
    """把库里存的 result_json 字符串还原成对象；没有就是 None。"""
    return json.loads(row["result_json"]) if row["result_json"] else None


# ---------------------------------------------------------------- 状态机与假 worker

# 契约 §4：QUEUED → RUNNING → FINISHED，不许跳级，FINISHED 不能往回走
ALLOWED_TRANSITIONS = {
    "QUEUED": {"RUNNING"},
    "RUNNING": {"FINISHED"},
    "FINISHED": set(),
}


def can_transition(current: str, nxt: str) -> bool:
    """这次状态变化允许吗？所有改状态的地方都必须先过这一关。"""
    return nxt in ALLOWED_TRANSITIONS.get(current, set())


def advance_status(conn, job_id: str, current: str, nxt: str, result_obj: dict | None = None) -> bool:
    """把任务从 current 推进到 nxt。成功返回 True，状态已经变了返回 False。"""
    if not can_transition(current, nxt):
        return False

    if result_obj is None:
        cur = conn.execute(
            "UPDATE jobs SET status = ? WHERE job_id = ? AND status = ?",
            (nxt, job_id, current),
        )
    else:
        cur = conn.execute(
            "UPDATE jobs SET status = ?, result_json = ? WHERE job_id = ? AND status = ?",
            (nxt, json.dumps(result_obj, ensure_ascii=False), job_id, current),
        )
    conn.commit()
    return cur.rowcount == 1


# ---------------------------------------------------------------- 执行层接缝

def judge(job: dict) -> dict:
    """契约 v1.1 §7 的唯一接缝：接单层只调用它，不实现执行。

    本期为假实现：不编译、不运行，固定返回 AC；
    将来接入真实执行器时保持同一签名与返回结构不变。
    """
    return {
        "verdict": "AC",
        "diagnostics": {"compile_log": None, "runtime_error": None},
    }


def process_one(conn, work_seconds: float) -> bool:
    """取一条排队中的任务跑完。取到了返回 True，队列空了返回 False。"""
    row = conn.execute(
        "SELECT job_id, raw_body FROM jobs WHERE status = 'QUEUED' ORDER BY created_at LIMIT 1"
    ).fetchone()
    if row is None:
        return False

    job_id = row["job_id"]

    # 抢：只有 QUEUED 的能改成 RUNNING，防止两个 worker 抢同一条
    cur = conn.execute(
        "UPDATE jobs SET status = 'RUNNING' WHERE job_id = ? AND status = 'QUEUED'",
        (job_id,),
    )
    conn.commit()
    if cur.rowcount != 1:
        return True                      # 被别人抢走了，下一轮再说

    try:
        payload = json.loads(row["raw_body"])
    except (TypeError, ValueError):
        payload = {}
    job = {
        "job_id": job_id,
        "source_code": payload.get("source_code"),
        "metadata": payload.get("metadata"),
        "bundle_sha256": payload.get("bundle_sha256"),
        "bundle_url": payload.get("bundle_url"),
    }

    time.sleep(work_seconds)             # 假装在编译、运行

    try:
        result = judge(job)
    except Exception as exc:             # 任何异常都必须落到终态
        result = {
            "verdict": "SYSTEM_ERROR",
            "diagnostics": {"compile_log": None, "runtime_error": type(exc).__name__},
        }
    advance_status(conn, job_id, "RUNNING", "FINISHED", result)
    return True


def worker_loop(stop_event: threading.Event, work_seconds: float) -> None:
    """后台线程：一直从队里领任务，直到收到停止信号。"""
    conn = get_db()                      # 每个线程自己开一个连接
    try:
        while not stop_event.is_set():
            try:
                did_work = process_one(conn, work_seconds)
            except Exception as exc:     # worker 线程不能因为一次异常就悄悄死掉
                print(f"[worker] unexpected error: {exc}", file=sys.stderr)
                stop_event.wait(0.5)
                continue
            if not did_work:
                stop_event.wait(0.05)    # 没活干就歇 50 毫秒再看
    finally:
        conn.close()


def start_worker(work_seconds: float = 1.0) -> tuple[threading.Thread, threading.Event]:
    """启动假 worker 线程，返回 (线程, 停止开关)。"""
    stop_event = threading.Event()
    thread = threading.Thread(
        target=worker_loop,
        args=(stop_event, work_seconds),
        daemon=True,
        name="fake-worker",
    )
    thread.start()
    return thread, stop_event


def recover_stale_running(conn) -> int:
    """服务启动时调用：把上次进程留下的 RUNNING 全部刷回 QUEUED。

    为什么必须做：进程在 RUNNING 那一秒被关掉/崩溃，这条任务就永远停在 RUNNING，
    网站轮询一辈子等不到终态。刷回 QUEUED 后，新起的 worker 会重新领取它。

    这是唯一一条不经过 can_transition() 的状态修改，只在启动时执行一次；
    worker 正常流程仍严格走 QUEUED → RUNNING → FINISHED（由自测 T36 保证）。
    """
    cur = conn.execute(
        "UPDATE jobs SET status = 'QUEUED', result_json = NULL WHERE status = 'RUNNING'"
    )
    conn.commit()
    return cur.rowcount


def recover_on_startup() -> int:
    """启动恢复的入口：开一次连接，恢复完关掉，返回恢复条数。"""
    conn = get_db()
    try:
        return recover_stale_running(conn)
    finally:
        conn.close()


# ---------------------------------------------------------------- 幂等指纹

def fingerprint(body: dict) -> str:
    """契约 v1.1 §3：只取解析后的四个字段，规范化后取 sha256。

    键顺序、空白、未知字段都不影响结果（因为这里只挑四个字段、sort_keys 排序）。
    """
    canonical = {
        "source_code": body["source_code"],
        "metadata": body["metadata"],        # 整个 metadata 对象都参与
        "bundle_sha256": body["bundle_sha256"],
        "bundle_url": body["bundle_url"],
    }
    text = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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
    if "source_code" not in body:
        return "missing field: source_code"
    if not isinstance(body["source_code"], str):
        return "source_code must be a string"
    if body["source_code"].strip() == "":
        return "source_code must not be empty"

    if "metadata" not in body:
        return "missing field: metadata"
    if not isinstance(body["metadata"], dict):
        return "metadata must be an object"
    if "language" not in body["metadata"]:
        return "missing field: metadata.language"
    language = body["metadata"]["language"]
    if not isinstance(language, str) or language not in LANGUAGES:
        return "metadata.language must be one of: cpp17, python3"

    if "bundle_sha256" not in body:
        return "missing field: bundle_sha256"
    sha = body["bundle_sha256"]
    if not isinstance(sha, str) or not SHA256_RE.match(sha):
        return "bundle_sha256 must be 64 lowercase hex characters"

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

    fp = fingerprint(body)

    conn = get_db()
    try:
        # 一句话完成「没就插、有就不动」：靠主键唯一性，数据库保证原子
        cur = conn.execute(
            "INSERT INTO jobs (job_id, raw_body, fingerprint, status, created_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(job_id) DO NOTHING",
            (job_id, raw, fp, "QUEUED", time.time()),
        )
        inserted = cur.rowcount == 1
        conn.commit()

        if inserted:
            return jsonify({"job_id": job_id, "status": "QUEUED", "result": None}), 202

        row = conn.execute(
            "SELECT job_id, status, fingerprint, raw_body, result_json FROM jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    finally:
        conn.close()

    existing_fp = row["fingerprint"]
    if existing_fp is None:
        # 兼容旧数据：历史行没有写指纹，用原始请求补算
        existing_fp = fingerprint(json.loads(row["raw_body"]))

    if existing_fp != fp:
        return error("JOB_CONFLICT", "job_id already exists with different request content", 409)

    return jsonify({"job_id": row["job_id"], "status": row["status"], "result": result_of(row)}), 200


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

    return jsonify({"job_id": row["job_id"], "status": row["status"], "result": result_of(row)}), 200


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
JOB4 = "33333333-4444-4555-8666-777777777777"
JOB5 = "55555555-6666-4777-8888-999999999999"
JOB6 = "66666666-7777-4888-8999-aaaaaaaaaaaa"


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

    def put(job_id, payload, raw_text=None):
        return client.put(
            f"/judge_api/jobs/{job_id}",
            data=raw_text if raw_text is not None else json.dumps(payload),
            content_type="application/json",
            headers=auth,
        )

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
    r = put(JOB1, SAMPLE)
    b = r.get_json()
    check("T5 首次 PUT → 202 QUEUED", r.status_code == 202 and b.get("status") == "QUEUED" and b.get("result") is None, f"得到 {r.status_code} {b}")

    r = client.get(f"/judge_api/jobs/{JOB1}", headers=auth)
    b = r.get_json()
    check("T6 GET 同 ID → 200 QUEUED", r.status_code == 200 and b.get("status") == "QUEUED", f"得到 {r.status_code} {b}")

    r = client.get(f"/judge_api/jobs/{JOB2}", headers=auth)
    b = r.get_json()
    check("T7 GET 不存在 → 404 统一错误体", r.status_code == 404 and b["error"]["code"] == "NOT_FOUND" and "message" in b["error"], f"得到 {r.status_code} {b}")

    # ---- job_id / JSON 格式 ----
    r = put("abc", SAMPLE)
    b = r.get_json()
    check("T8 非法 job_id → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_JOB_ID", f"得到 {r.status_code} {b}")

    r = put(JOB2, None, raw_text="{not json")
    b = r.get_json()
    check("T9 非法 JSON → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_BODY", f"得到 {r.status_code} {b}")

    r = put(JOB2, None, raw_text="[1,2,3]")
    b = r.get_json()
    check("T10 JSON 非对象 → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_BODY", f"得到 {r.status_code} {b}")

    # ---- 四字段校验 ----
    r = put(JOB2, {k: v for k, v in SAMPLE.items() if k != "source_code"})
    b = r.get_json()
    check("T11 缺 source_code → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_FIELD", f"得到 {r.status_code} {b}")

    r = put(JOB2, {**SAMPLE, "metadata": {}})
    b = r.get_json()
    check("T12 缺 metadata.language → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_FIELD", f"得到 {r.status_code} {b}")

    r = put(JOB2, {**SAMPLE, "metadata": {"language": "java"}})
    b = r.get_json()
    check("T13 非法 language → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_FIELD", f"得到 {r.status_code} {b}")

    r = put(JOB2, {**SAMPLE, "bundle_sha256": "abc123"})
    b = r.get_json()
    check("T14 非法 bundle_sha256 → 400", r.status_code == 400 and b["error"]["code"] == "INVALID_FIELD", f"得到 {r.status_code} {b}")

    r = put(JOB2, {**SAMPLE, "bundle_sha256": "A" * 64})
    b = r.get_json()
    check("T15 sha 大写也算非法 → 400", r.status_code == 400, f"得到 {r.status_code} {b}")

    r = put(JOB2, {**SAMPLE, "source_code": 123})
    b = r.get_json()
    check("T16 source_code 不是字符串 → 400", r.status_code == 400, f"得到 {r.status_code} {b}")

    r = put(JOB3, {**SAMPLE, "extra": "ignored"})
    b = r.get_json()
    check("T17 多余字段被忽略，仍 202", r.status_code == 202, f"得到 {r.status_code} {b}")

    # ---- 幂等：同 ID 同内容 / 键序打乱 / 未知字段 ----
    r = put(JOB1, SAMPLE)
    b = r.get_json()
    check("T18 同 ID 同内容再 PUT → 200", r.status_code == 200 and b.get("status") == "QUEUED", f"得到 {r.status_code} {b}")

    reordered_text = json.dumps(
        {
            "bundle_url": SAMPLE["bundle_url"],
            "bundle_sha256": SAMPLE["bundle_sha256"],
            "extra_unknown": "xyz",          # 顶层的未知字段：忽略，不算内容
            "metadata": {"language": "python3"},
            "source_code": SAMPLE["source_code"],
        },
        indent=4,          # 多了换行和缩进
        ensure_ascii=False,
    )
    r = put(JOB1, None, raw_text=reordered_text)
    b = r.get_json()
    check("T19 键序打乱+空白+未知字段 → 200", r.status_code == 200, f"得到 {r.status_code} {b}")

    # ---- 幂等：同 ID 不同内容 ----
    changed_code = {**SAMPLE, "source_code": SAMPLE["source_code"].replace("print", "print ") }
    r = put(JOB1, changed_code)
    b = r.get_json()
    check("T20 改 source_code 一个字符 → 409", r.status_code == 409 and b["error"]["code"] == "JOB_CONFLICT", f"得到 {r.status_code} {b}")

    r = client.get(f"/judge_api/jobs/{JOB1}", headers=auth)
    b = r.get_json()
    check("T21 409 之后 GET：状态仍是 QUEUED", r.status_code == 200 and b.get("status") == "QUEUED", f"得到 {r.status_code} {b}")

    r = put(JOB1, {**SAMPLE, "metadata": {"language": "cpp17"}})
    b = r.get_json()
    check("T22 只改 metadata.language 也 → 409", r.status_code == 409, f"得到 {r.status_code} {b}")

    # ---- 并发：20 个同 ID 同内容 ----
    results = []
    lock = threading.Lock()

    def worker():
        c = app.test_client()
        resp = c.put(
            f"/judge_api/jobs/{JOB4}",
            data=json.dumps(SAMPLE),
            content_type="application/json",
            headers=auth,
        )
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
    check(f"T23 20 并发 → 1×202 + 19×200 + 0×409（实际 {n202}/{n200}/{n409}）",
          n202 == 1 and n200 == 19 and n409 == 0 and len(results) == 20,
          f"得到 {sorted(results)}")

    conn = get_db()
    row = conn.execute("SELECT raw_body, fingerprint FROM jobs WHERE job_id = ?", (JOB1,)).fetchone()
    count4 = conn.execute("SELECT COUNT(*) AS c FROM jobs WHERE job_id = ?", (JOB4,)).fetchone()["c"]
    conn.close()
    check("T24 并发后库里该 job_id 恰好 1 条", count4 == 1, f"实际 {count4} 条")
    check("T25 409 没覆盖原任务内容", row["raw_body"] == json.dumps(SAMPLE), "原 raw_body 被改了")

    r = put(JOB1, {**SAMPLE, "metadata": {"language": "python3", "extra_meta": 1}})
    b = r.get_json()
    check("T26 metadata 里加字段也算改了内容 → 409", r.status_code == 409, f"得到 {r.status_code} {b}")

    # ---- 状态机 + 假 worker ----
    check("T27 非法跳级被拒（QUEUED 不能直达 FINISHED）", not can_transition("QUEUED", "FINISHED"))
    check("T28 终态不可回退（FINISHED 不能回 RUNNING）", not can_transition("FINISHED", "RUNNING"))

    r = put(JOB5, SAMPLE)
    check("T29 新任务首次 PUT → 202 QUEUED", r.status_code == 202 and r.get_json().get("status") == "QUEUED", f"得到 {r.status_code} {r.get_json()}")

    worker_thread, stop_event = start_worker(work_seconds=0.3)

    seen_statuses = []
    final_body = None
    deadline = time.time() + 5
    while time.time() < deadline:
        r = client.get(f"/judge_api/jobs/{JOB5}", headers=auth)
        b = r.get_json()
        status = b.get("status")
        if not seen_statuses or seen_statuses[-1] != status:
            seen_statuses.append(status)
        if status == "FINISHED":
            final_body = b
            break
        time.sleep(0.02)

    stop_event.set()
    worker_thread.join(timeout=2)

    check("T30 轮询中见过 RUNNING（QUEUED → RUNNING → FINISHED）",
          seen_statuses[:2] == ["QUEUED", "RUNNING"] and seen_statuses[-1] == "FINISHED",
          f"实际经过：{seen_statuses}")

    expected_result = {"verdict": "AC", "diagnostics": {"compile_log": None, "runtime_error": None}}
    check("T31 终态 result = AC + diagnostics",
          final_body is not None and final_body.get("result") == expected_result,
          f"得到 {final_body}")
    check("T32 result 只含 verdict 和 diagnostics 两个字段",
          final_body is not None and set(final_body["result"].keys()) == {"verdict", "diagnostics"},
          f"得到 {final_body}")
    check("T33 diagnostics 只含 compile_log 和 runtime_error",
          final_body is not None and set(final_body["result"]["diagnostics"].keys()) == {"compile_log", "runtime_error"},
          f"得到 {final_body}")

    r = client.get(f"/judge_api/jobs/{JOB5}", headers=auth)
    b = r.get_json()
    check("T34 FINISHED 后再 GET 仍 200 且结果不变",
          r.status_code == 200 and b.get("status") == "FINISHED" and b.get("result") == expected_result,
          f"得到 {r.status_code} {b}")

    r = put(JOB5, SAMPLE)
    b = r.get_json()
    check("T35 FINISHED 后同内容再 PUT → 200 且不回 QUEUED",
          r.status_code == 200 and b.get("status") == "FINISHED" and b.get("result") == expected_result,
          f"得到 {r.status_code} {b}")

    # ---- 重启恢复 ----
    check("T36 正常流程里 RUNNING 不能退回 QUEUED",
          not can_transition("RUNNING", "QUEUED"),
          "状态表把 RUNNING→QUEUED 放开了，worker 可能会乱退")

    r = put(JOB6, SAMPLE)
    check("T37 新任务 JOB6 → 202 QUEUED", r.status_code == 202, f"得到 {r.status_code}")

    # 模拟“进程在 RUNNING 时被杀”：直接写库造一条 RUNNING
    conn = get_db()
    conn.execute("UPDATE jobs SET status = 'RUNNING' WHERE job_id = ?", (JOB6,))
    conn.commit()
    conn.close()

    r = client.get(f"/judge_api/jobs/{JOB6}", headers=auth)
    check("T38 模拟崩溃现场：库里只剩 RUNNING", r.get_json().get("status") == "RUNNING", f"得到 {r.get_json()}")

    n_recovered = recover_on_startup()
    r = client.get(f"/judge_api/jobs/{JOB6}", headers=auth)
    check("T39 重启恢复：RUNNING → QUEUED",
          n_recovered == 1 and r.get_json().get("status") == "QUEUED",
          f"恢复 {n_recovered} 条，GET 得到 {r.get_json()}")

    check("T40 恢复是幂等的：再跑一次恢复 0 条", recover_on_startup() == 0)

    r = client.get(f"/judge_api/jobs/{JOB5}", headers=auth)
    check("T41 恢复不会碰已 FINISHED 的任务",
          r.get_json().get("status") == "FINISHED" and r.get_json().get("result") == expected_result,
          f"得到 {r.get_json()}")

    worker_thread2, stop_event2 = start_worker(work_seconds=0.2)
    recovered_final = None
    deadline = time.time() + 5
    while time.time() < deadline:
        r = client.get(f"/judge_api/jobs/{JOB6}", headers=auth)
        b = r.get_json()
        if b.get("status") == "FINISHED":
            recovered_final = b
            break
        time.sleep(0.02)
    stop_event2.set()
    worker_thread2.join(timeout=2)

    check("T42 恢复后的任务能被新 worker 跑到 FINISHED + AC",
          recovered_final is not None and recovered_final.get("result") == expected_result,
          f"得到 {recovered_final}")

    seam_result = judge({"job_id": JOB5})
    check("T43 执行层接缝 judge(job) 返回契约规定的结果结构",
          seam_result == expected_result,
          f"得到 {seam_result}")

    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n通过 {passed} 项，失败 {failed} 项")
    sys.exit(0 if failed == 0 else 1)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        init_db()
        recovered = recover_on_startup()     # 启动恢复：把上次残留的 RUNNING 刷回 QUEUED
        if recovered:
            print(f"[startup] 恢复 {recovered} 条 RUNNING 任务 → QUEUED")
        start_worker()                       # 起后台线程：把 QUEUED 推到 FINISHED
        app.run(host="127.0.0.1", port=int(os.environ.get("PORT", "5001")))
else:
    init_db()
