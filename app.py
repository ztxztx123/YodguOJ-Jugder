"""YogduOJ 判题机 · 接单服务（HTTP 接口层）

判题机对外的「前台」：网站通过 HTTP 发任务、查进度；本文件负责收单、鉴权、
字段校验、幂等、SQLite 持久化、状态机推进和重启恢复。真实编译/执行/比对
不在本文件内，目前由固定返回 AC 的假 worker 代替。

接口（契约见 CONTRACT.md v1.4）：
  PUT  /judge_api/jobs/<job_id>   发单：首次 202；同 ID 同内容 200；同 ID 不同内容 409
  GET  /judge_api/jobs/<job_id>   查单：200 返回 status 与 result；查无此单 404
  鉴权：Authorization: Bearer <service_token>（config.json 默认 dev-token）

任务状态：QUEUED → RUNNING → FINISHED（不可跳级、不可回退）
结果结构：{"verdict": "AC"|"WA"|..., "diagnostics": {"compile_log", "runtime_error"}}
持久化：SQLite 文件（默认 judge.db，已由 .gitignore 排除）
后台 worker：默认每条任务约 1 秒完成，固定结果 AC；将来接入真实执行器时替换该环节
重启恢复：启动时把残留的 RUNNING 刷回 QUEUED，避免任务永久卡住

运行：
  python app.py                         启动服务（默认监听 0.0.0.0:5001）
  测试位于 tests/ 目录（unittest）：
  python -m unittest discover -s tests -t . -v

配置：
  config.json（主机 / 端口 / 数据库路径 / 服务令牌 / worker 参数），由 config.py 读取；
  环境变量（HOST、PORT、JUDGE_DB、JUDGE_TOKEN、JUDGE_WORKER_WORK_SECONDS、
  JUDGE_WORKER_IDLE_SECONDS、JUDGE_CONFIG）可覆盖配置文件中的对应项。
"""

import hashlib
import json
import re
import sqlite3
import sys
import threading
import time

from flask import Flask, jsonify, request
from werkzeug.exceptions import HTTPException

import config

app = Flask(__name__)

# 契约 v1.4 §2.2：小写连字符 UUID
JOB_ID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

# 契约 v1.4 §2.2：首版只支持这两种语言
LANGUAGES = {"python3", "cpp17"}

# 题包 SHA-256：64 位小写十六进制
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def get_db() -> sqlite3.Connection:
    # timeout=30：并发写时如果数据库被别人锁着，最多等 30 秒而不是立刻报错
    conn = sqlite3.connect(config.database_path(), timeout=30)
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
    """统一错误响应体：契约 v1.4 §2.5"""
    return jsonify({"error": {"code": code, "message": message}}), status


def service_unavailable():
    """契约 v1.4 §2.2 / §2.3 / §2.5：服务暂时无法接单或查询，返回统一 503 错误体。"""
    return error("SERVICE_UNAVAILABLE", "judge service temporarily unavailable", 503)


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
    """契约 v1.4 §7 的唯一接缝：接单层只调用它，不实现执行。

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


def worker_loop(stop_event: threading.Event, work_seconds: float, idle_seconds: float) -> None:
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
                stop_event.wait(idle_seconds)   # 没活干就按配置的间隔再看
    finally:
        conn.close()


def start_worker(
    work_seconds: float | None = None, idle_seconds: float | None = None
) -> tuple[threading.Thread, threading.Event]:
    """启动假 worker 线程，返回 (线程, 停止开关)；参数缺省时读 config.json。"""
    cfg_work, cfg_idle = config.worker_settings()
    if work_seconds is None:
        work_seconds = cfg_work
    if idle_seconds is None:
        idle_seconds = cfg_idle
    stop_event = threading.Event()
    thread = threading.Thread(
        target=worker_loop,
        args=(stop_event, work_seconds, idle_seconds),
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
    """契约 v1.4 §3：只取解析后的四个字段，规范化后取 sha256。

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
    if header[len(prefix):].strip() != config.service_token():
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

    try:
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
    except (sqlite3.Error, OSError):
        # 数据库被锁 / 不可用 / 损坏：暂时接不了单，让网站稍后重试（契约 §2.2 503）
        return service_unavailable()

    existing_fp = row["fingerprint"]
    if existing_fp is None:
        # 兼容旧数据：历史行没有写指纹，用原始请求补算
        try:
            existing_fp = fingerprint(json.loads(row["raw_body"]))
        except (ValueError, TypeError):
            return service_unavailable()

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

    try:
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT job_id, status, result_json FROM jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        # 数据库被锁 / 不可用 / 损坏：暂时查不了，让网站稍后重试（契约 §2.3 503）
        return service_unavailable()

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


@app.errorhandler(Exception)
def handle_unexpected(exc):
    # 兜底：任何没被路由自己处理的异常，都按「服务暂时无法接单/查询」回 503 统一错误体。
    # 契约 §2.5 的状态码表里没有 500，503 必须是保留出口，也不能回 HTML 或空 body。
    if isinstance(exc, HTTPException):
        status = exc.code or 500
        if status < 500:
            # 未单独注册的 4xx（如 415）：保留原状态码，但 body 仍是统一错误体
            return error("INVALID_REQUEST", exc.description or "request error", status)
    return service_unavailable()


def main() -> None:
    """启动服务：读配置 → 建表 → 恢复残留任务 → 起假 worker → 监听 HTTP。"""
    cfg = config.load_config()
    init_db()
    recovered = recover_on_startup()     # 启动恢复：把上次残留的 RUNNING 刷回 QUEUED
    if recovered:
        print(f"[startup] 恢复 {recovered} 条 RUNNING 任务 → QUEUED")
    start_worker(cfg.worker_work_seconds, cfg.worker_idle_seconds)  # 后台把 QUEUED 推到 FINISHED
    app.run(host=cfg.host, port=cfg.port)


if __name__ == "__main__":
    main()
