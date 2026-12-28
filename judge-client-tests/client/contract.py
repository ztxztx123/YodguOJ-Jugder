"""YogduOJ 判题机接单层 —— 接口契约常量（对应 CONTRACT.md v1.1）。

本模块是客户端中唯一出现“契约字面量”的地方：
    * 接口路径
    * PUT 请求体字段
    * 状态码语义
    * 任务状态
    * 语言标识与默认 metadata

如果后续核对到 CONTRACT.md v1.1 与本文件的假设有出入，只需要修改本文件，
无需改动 HTTP 传输层、轮询层和命令行层。
"""
from __future__ import annotations

import copy
import re
from typing import Any

# ---------------------------------------------------------------------------
# 接口路径
# ---------------------------------------------------------------------------
API_PREFIX = "/judge_api"
#: PUT /judge_api/jobs/{job_id}   GET /judge_api/jobs/{job_id}
JOB_PATH_TEMPLATE = "/judge_api/jobs/{job_id}"

# ---------------------------------------------------------------------------
# PUT 请求体：严格只允许以下四个字段，不得增删
# ---------------------------------------------------------------------------
PUT_BODY_FIELDS = ("source_code", "metadata", "bundle_sha256", "bundle_url")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# ---------------------------------------------------------------------------
# 语言与默认 metadata
# ---------------------------------------------------------------------------
LANG_PYTHON3 = "python3"
LANG_CPP17 = "cpp17"
LANGUAGE_DISPLAY = {LANG_PYTHON3: "Python3", LANG_CPP17: "C++17"}
DEFAULT_METADATA: dict[str, dict[str, Any]] = {
    # CONTRACT v1.1 §2.2：首版仅要求 metadata.language，不擅自增加其他字段
    LANG_PYTHON3: {"language": LANG_PYTHON3},
    LANG_CPP17: {"language": LANG_CPP17},
}

# ---------------------------------------------------------------------------
# 结果结构（CONTRACT v1.1 §2.4）
# ---------------------------------------------------------------------------
VERDICTS = ("AC", "WA", "CE", "RE", "TLE", "MLE", "SYSTEM_ERROR")
RESULT_KEYS = ("verdict", "diagnostics")
DIAGNOSTIC_KEYS = ("compile_log", "runtime_error")

# ---------------------------------------------------------------------------
# 任务状态
# ---------------------------------------------------------------------------
STATUS_QUEUED = "QUEUED"
STATUS_RUNNING = "RUNNING"
STATUS_FINISHED = "FINISHED"
ACTIVE_STATUSES = (STATUS_QUEUED, STATUS_RUNNING)
KNOWN_STATUSES = (STATUS_QUEUED, STATUS_RUNNING, STATUS_FINISHED)

# ---------------------------------------------------------------------------
# HTTP 状态码语义（仅用于展示与分支判断）
# ---------------------------------------------------------------------------
PUT_STATUS_MEANINGS = {
    200: "重复提交且内容一致：任务已存在，判题机幂等返回（200 OK）",
    202: "任务已受理并进入队列（202 Accepted）",
    400: "请求不合法：job_id 或请求体字段不符合契约（400 Bad Request）",
    401: "未授权：缺失或错误的 Bearer Token（401 Unauthorized）",
    409: "冲突：同一 job_id 已存在，且本次提交内容不同（409 Conflict）",
    503: "判题机暂时不可用，可稍后重试（503 Service Unavailable）",
}
GET_STATUS_MEANINGS = {
    200: "查询成功，响应中包含任务状态与 result（200 OK）",
    400: "请求不合法：job_id 不符合契约格式（400 Bad Request）",
    401: "未授权：缺失或错误的 Bearer Token（401 Unauthorized）",
    404: "任务不存在：该 job_id 未在判题机登记（404 Not Found）",
    503: "判题机暂时不可用，可稍后重试（503 Service Unavailable）",
}


class PayloadValidationError(ValueError):
    """PUT 请求体不符合契约时的异常。"""


class JobIdError(ValueError):
    """job_id 明显不可用时（空、含空白字符）的异常。"""


# ---------------------------------------------------------------------------
# job_id 校验
# ---------------------------------------------------------------------------
def validate_job_id(job_id: Any) -> str:
    """基础校验：非空字符串、不含空白字符。

    不强制要求 UUID 格式——格式是否合法由判题机判定（非法时应返回 400），
    客户端保留这个能力以便验证 400 分支。
    """
    if not isinstance(job_id, str) or not job_id:
        raise JobIdError("job_id 不能为空")
    if any(ch.isspace() for ch in job_id):
        raise JobIdError("job_id 不能包含空白字符")
    return job_id


# ---------------------------------------------------------------------------
# PUT 请求体构造与校验
# ---------------------------------------------------------------------------
def validate_put_payload(payload: Any) -> dict[str, Any]:
    """严格校验 PUT 请求体：必须且只能包含契约规定的四个字段。"""
    if not isinstance(payload, dict):
        raise PayloadValidationError("请求体必须是 JSON 对象（dict）")

    keys = set(payload.keys())
    missing = [name for name in PUT_BODY_FIELDS if name not in keys]
    extra = sorted(keys - set(PUT_BODY_FIELDS))
    if missing:
        raise PayloadValidationError(f"请求体缺少契约字段: {', '.join(missing)}")
    if extra:
        raise PayloadValidationError(
            f"请求体包含契约之外的字段（不允许擅自增加）: {', '.join(extra)}"
        )

    source_code = payload["source_code"]
    if not isinstance(source_code, str) or not source_code.strip():
        raise PayloadValidationError("source_code 必须是非空字符串")

    metadata = payload["metadata"]
    if not isinstance(metadata, dict) or not metadata:
        raise PayloadValidationError("metadata 必须是非空 JSON 对象")
    language = metadata.get("language")
    if not isinstance(language, str) or language not in DEFAULT_METADATA:
        supported = ", ".join(sorted(DEFAULT_METADATA))
        raise PayloadValidationError(
            f"metadata.language 必须为受支持的语言标识（支持: {supported}）"
        )

    bundle_sha256 = payload["bundle_sha256"]
    if not isinstance(bundle_sha256, str) or not SHA256_RE.match(bundle_sha256):
        raise PayloadValidationError(
            "bundle_sha256 必须是 64 位小写十六进制字符串（SHA-256）"
        )

    bundle_url = payload["bundle_url"]
    if not isinstance(bundle_url, str) or not bundle_url.startswith(("http://", "https://")):
        raise PayloadValidationError("bundle_url 必须是 http:// 或 https:// 开头的字符串")

    return payload


def build_put_payload(
    *,
    source_code: str,
    metadata: dict[str, Any],
    bundle_sha256: str,
    bundle_url: str,
) -> dict[str, Any]:
    """按契约顺序构造并校验 PUT 请求体，保证不出现多余字段。"""
    payload = {
        "source_code": source_code,
        "metadata": metadata,
        "bundle_sha256": bundle_sha256,
        "bundle_url": bundle_url,
    }
    return validate_put_payload(payload)


def default_metadata(language: str) -> dict[str, Any]:
    """返回指定语言的默认 metadata 副本。"""
    if language not in DEFAULT_METADATA:
        supported = ", ".join(sorted(DEFAULT_METADATA))
        raise PayloadValidationError(f"不支持的语言标识 {language!r}（支持: {supported}）")
    return copy.deepcopy(DEFAULT_METADATA[language])


# ---------------------------------------------------------------------------
# 响应解析（容忍字段缺失，不因响应异常而崩溃）
# ---------------------------------------------------------------------------
def extract_job_status(body: Any) -> str | None:
    """从 GET 200 响应体中提取任务状态，规范化为大写。"""
    if not isinstance(body, dict):
        return None
    for key in ("status", "state"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().upper()
    return None


def extract_job_result(body: Any) -> Any:
    """从 GET 200 响应体中提取 result 字段；不存在时返回 None。"""
    if not isinstance(body, dict):
        return None
    return body.get("result")


def extract_error(body: Any) -> tuple[str | None, str | None]:
    """解析契约错误体 ``{"error": {"code", "message"}}``，返回 (code, message)。

    非契约结构或解析失败时返回 (None, None)，调用方展示原始响应体即可。
    """
    if not isinstance(body, dict):
        return None, None
    error = body.get("error")
    if not isinstance(error, dict):
        return None, None
    code = error.get("code") if isinstance(error.get("code"), str) else None
    message = error.get("message") if isinstance(error.get("message"), str) else None
    return code, message
