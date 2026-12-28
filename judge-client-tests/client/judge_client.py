#!/usr/bin/env python3
"""YogduOJ 判题机接单层 —— 虚拟 HTTP 客户端。

用途：在网站尚未完成时，模拟网站按 CONTRACT.md v1.1 向判题机发送评测请求。
范围：只做 HTTP 交互（PUT 发单 / GET 查单 / 自动轮询 / 命令行菜单），
      不编译、不执行、不下载题包、不做沙箱，也不包含任何判题机服务端逻辑。

启动方式（在 judge-client-tests/ 目录下）：
    python client/judge_client.py
    python -m client.judge_client
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
import uuid
from dataclasses import dataclass
from typing import Any, Callable

# 允许以脚本方式直接运行：把项目根目录加入 sys.path，便于导入 config 与 client 包
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)

import config as config_module  # noqa: E402
from client import contract  # noqa: E402
from client.api import ApiResponse, JudgeApi  # noqa: E402
from client.poller import PollController, PollEvent, PollResult, poll_job  # noqa: E402

__version__ = "1.0.0"

SAMPLES_DIR = os.path.join(_PROJECT_ROOT, "samples")
SAMPLE_FILES = {
    contract.LANG_PYTHON3: os.path.join(SAMPLES_DIR, "hello_py3.py"),
    contract.LANG_CPP17: os.path.join(SAMPLES_DIR, "hello_cpp17.cpp"),
}


# ===========================================================================
# 通用工具
# ===========================================================================
def generate_job_id() -> str:
    """生成符合契约要求的小写连字符 UUID（UUID v4，36 字符）。"""
    return str(uuid.uuid4())


def compute_bundle_sha256(source_code: str) -> str:
    """虚拟客户端没有真实题包：默认用源码 UTF-8 字节的 SHA-256 作为占位值。"""
    return hashlib.sha256(source_code.encode("utf-8")).hexdigest()


def read_text_file(path: str) -> str:
    """读取源码文本（utf-8-sig 可兼容带 BOM 的文件）。"""
    with open(path, "r", encoding="utf-8-sig") as fh:
        return fh.read()


# ===========================================================================
# 客户端门面
# ===========================================================================
class JudgeClient:
    """虚拟 HTTP 客户端：封装发单、查单与自动轮询。"""

    def __init__(self, config: config_module.ClientConfig) -> None:
        self.config = config
        self.api = JudgeApi(config)

    # -- 生命周期 ----------------------------------------------------------
    def close(self) -> None:
        self.api.close()

    def __enter__(self) -> "JudgeClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    # -- 请求构造 ----------------------------------------------------------
    @staticmethod
    def generate_job_id() -> str:
        return generate_job_id()

    def build_job_payload(
        self,
        *,
        language: str,
        source_code: str,
        metadata: dict[str, Any] | None = None,
        bundle_url: str | None = None,
        bundle_sha256: str | None = None,
    ) -> dict[str, Any]:
        """构造并校验 PUT 请求体（严格四字段）。"""
        meta = metadata if metadata is not None else contract.default_metadata(language)
        if not isinstance(meta, dict) or not meta:
            raise contract.PayloadValidationError("metadata 必须是非空 JSON 对象")
        sha = bundle_sha256 if bundle_sha256 is not None else compute_bundle_sha256(source_code)
        url = (
            bundle_url
            if bundle_url is not None
            else self.config.default_bundle_url_template.format(bundle_sha256=sha)
        )
        return contract.build_put_payload(
            source_code=source_code,
            metadata=meta,
            bundle_sha256=sha,
            bundle_url=url,
        )

    # -- 业务操作 ----------------------------------------------------------
    def submit_job(self, job_id: str, payload: dict[str, Any]) -> ApiResponse:
        """PUT /judge_api/jobs/{job_id}。"""
        return self.api.put_job(job_id, payload)

    def query_job(self, job_id: str) -> ApiResponse:
        """GET /judge_api/jobs/{job_id}。"""
        return self.api.get_job(job_id)

    def poll_job(
        self,
        job_id: str,
        *,
        interval: float | None = None,
        max_interval: float | None = None,
        max_wait: float | None = None,
        controller: PollController | None = None,
        on_event: Callable[[PollEvent], None] | None = None,
    ) -> PollResult:
        """自动轮询直到 FINISHED / 手动停止 / 不可重试错误 / 达到最大等待时间。"""
        cfg = self.config
        return poll_job(
            self.api,
            job_id,
            interval=cfg.poll_interval if interval is None else interval,
            max_interval=(
                cfg.poll_retry_max_interval if max_interval is None else max_interval
            ),
            max_wait=cfg.poll_max_wait if max_wait is None else max_wait,
            controller=controller,
            on_event=on_event,
        )


# ===========================================================================
# 命令行交互
# ===========================================================================
class CliExit(Exception):
    """输入流结束（EOF）等需要退出 CLI 的情况。"""


class CliInputError(Exception):
    """用户输入不合法，可提示后返回主菜单。"""


@dataclass
class SubmittedJob:
    job_id: str
    payload: dict[str, Any]
    language: str


@dataclass
class CliSession:
    last_job: SubmittedJob | None = None


# ---------------------------------------------------------------------------
# 输出格式
# ---------------------------------------------------------------------------
def _force_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _print_json_block(value: Any, indent: str = "    ") -> None:
    text = json.dumps(value, ensure_ascii=False, indent=2)
    for line in text.splitlines():
        print(f"{indent}{line}")


def _print_result(result: Any) -> None:
    if result is None:
        print("    （暂无：result 为 null 或缺失，任务尚未产生结果）")
    elif isinstance(result, (dict, list)):
        _print_json_block(result)
    else:
        print(f"    {result}")


def _print_body(response: ApiResponse) -> None:
    if response.body is not None:
        _print_json_block(response.body)
    elif response.status_code is None:
        print("    （未收到服务器响应）")
    elif response.raw_text.strip():
        for line in response.raw_text.strip().splitlines():
            print(f"    {line}")
    else:
        print("    （响应体为空）")


def _print_response(response: ApiResponse, *, show_job_summary: bool = False) -> None:
    print()
    print(f"  请求: {response.method} {response.url}")
    print(f"  HTTP 状态码: {response.status_line}    耗时: {response.elapsed_ms} ms")
    print(f"  说明: {response.meaning}")
    if response.status_code is not None and not response.ok:
        code, message = contract.extract_error(response.body)
        if code or message:
            print(f"  错误码: {code or '（未提供）'}    错误信息: {message or '（未提供）'}")
    if response.status_code is None and response.error_message:
        print(f"  异常详情: [{response.error_kind}] {response.error_message}")
    if show_job_summary and response.status_code == 200:
        _print_job_summary(response.body)
    print("  服务器响应:")
    _print_body(response)


def _print_job_summary(body: Any) -> None:
    if not isinstance(body, dict):
        print("  任务状态: （响应不是 JSON 对象，无法解析 status）")
        return
    status = contract.extract_job_status(body)
    result = contract.extract_job_result(body)
    print(f"  任务状态: {status if status else '（响应中缺少 status 字段）'}")
    print("  评测结果 result:")
    _print_result(result)


def _print_poll_event(event: PollEvent) -> None:
    resp = event.response
    status_line = resp.status_line if resp is not None else "无响应"

    if event.kind == "active":
        print(
            f"  [第 {event.round} 次查询] HTTP {status_line} → 任务状态: {event.status}，"
            f"{event.delay:g} 秒后再次查询…"
        )
    elif event.kind == "finished":
        print(f"  [第 {event.round} 次查询] HTTP {status_line} → 任务状态: {event.status}（终态）")
    elif event.kind == "retry":
        if resp is not None and resp.error_kind is not None:
            reason = resp.meaning
        elif resp is not None:
            reason = f"HTTP {status_line}：{resp.meaning}"
        else:
            reason = "请求未完成"
        if event.message:
            reason = f"{reason}（{event.message}）"
        known = event.status if event.status else "暂无（尚未成功查询到状态）"
        print(f"  [第 {event.round} 次查询] {reason}")
        print(f"      保留已知状态: {known}；{event.delay:g} 秒后重试…")
    elif event.kind == "time_limit":
        print(f"  [第 {event.round} 次查询] 已达到最大轮询等待时间，停止轮询。")
    # fatal 事件不单独打印，由最终汇总块统一说明


def _token_preview(token: str) -> str:
    if not token:
        return "未配置（请设置环境变量 JUDGE_API_TOKEN）"
    tail = token[-4:] if len(token) >= 4 else "****"
    return f"已配置（Bearer ****{tail}）"


def _print_menu(config: config_module.ClientConfig, session: CliSession) -> None:
    print()
    print("=" * 64)
    print(f" YogduOJ 虚拟 HTTP 客户端 v{__version__}（判题机接单层模拟）")
    print("-" * 64)
    print(f" 服务地址 : {config.base_url}")
    print(f" Token    : {_token_preview(config.token)}")
    print(
        f" 超时     : {config.request_timeout:g} 秒"
        f"    轮询间隔: {config.poll_interval:g} 秒"
        f"（失败退避上限 {config.poll_retry_max_interval:g} 秒）"
    )
    if session.last_job is None:
        print(" 上次任务 : 无")
    else:
        label = contract.LANGUAGE_DISPLAY.get(session.last_job.language, session.last_job.language)
        print(f" 上次任务 : {session.last_job.job_id}（{label}）")
    print("-" * 64)
    print(" 1. 提交 Python3 评测任务")
    print(" 2. 提交 C++17 评测任务")
    print(" 3. 查询任务")
    print(" 4. 自动轮询任务")
    print(" 5. 使用相同 ID 重复提交")
    print(" 6. 使用相同 ID 提交不同内容")
    print(" 7. 退出")
    print("=" * 64)


# ---------------------------------------------------------------------------
# 输入辅助
# ---------------------------------------------------------------------------
def _ask(prompt: str, default: str = "") -> str:
    hint = f" [{default}]" if default else ""
    try:
        raw = input(f"{prompt}{hint}: ")
    except EOFError as exc:
        raise CliExit() from exc
    value = raw.strip()
    return value if value else default


def _resolve_job_id(*, default: str = "", allow_generate: bool = False) -> str:
    if allow_generate:
        value = _ask("job_id（留空自动生成小写连字符 UUID）")
        if not value:
            value = generate_job_id()
            print(f"  已自动生成 job_id: {value}")
        return value
    if default:
        value = _ask("job_id（留空沿用上次任务）", default)
    else:
        value = _ask("job_id")
    value = value.strip()
    try:
        return contract.validate_job_id(value)
    except contract.JobIdError as exc:
        raise CliInputError(str(exc)) from exc


def _load_source(language: str) -> tuple[str, str]:
    label = contract.LANGUAGE_DISPLAY[language]
    sample_path = SAMPLE_FILES[language]
    rel_sample = os.path.relpath(sample_path, _PROJECT_ROOT).replace("\\", "/")
    raw_path = _ask(f"{label} 源码文件路径（留空使用内置示例 {rel_sample}）")
    path = raw_path or sample_path
    if not os.path.isfile(path) and not os.path.isabs(path):
        candidate = os.path.join(_PROJECT_ROOT, path)
        if os.path.isfile(candidate):
            path = candidate
    if not os.path.isfile(path):
        raise CliInputError(f"源码文件不存在: {path}")
    try:
        source = read_text_file(path)
    except OSError as exc:
        raise CliInputError(f"读取源码文件失败: {exc}") from exc
    if not source.strip():
        raise CliInputError("源代码为空，无法提交")
    return source, os.path.abspath(path)


def _build_payload_interactive(client: JudgeClient, language: str) -> dict[str, Any]:
    source, source_path = _load_source(language)
    metadata = contract.default_metadata(language)
    sha256 = compute_bundle_sha256(source)
    default_url = client.config.default_bundle_url_template.format(bundle_sha256=sha256)
    bundle_url = _ask("bundle_url（留空使用默认占位地址）", default_url)
    print(f"  已读取源码: {source_path}（{len(source)} 字符）")

    payload = client.build_job_payload(
        language=language,
        source_code=source,
        metadata=metadata,
        bundle_url=bundle_url,
    )
    print(f"  语言: {contract.LANGUAGE_DISPLAY[language]}")
    print(f"  请求体字段: {', '.join(contract.PUT_BODY_FIELDS)}")
    print(f"  metadata: {json.dumps(payload['metadata'], ensure_ascii=False)}")
    print(f"  bundle_sha256: {payload['bundle_sha256']}")
    print(f"  bundle_url: {payload['bundle_url']}")
    return payload


# ---------------------------------------------------------------------------
# 各菜单动作
# ---------------------------------------------------------------------------
def action_submit(client: JudgeClient, session: CliSession, language: str) -> None:
    label = contract.LANGUAGE_DISPLAY[language]
    print(f"\n--- 提交 {label} 评测任务（PUT /judge_api/jobs/{{job_id}}）---")
    job_id = _resolve_job_id(allow_generate=True)
    payload = _build_payload_interactive(client, language)

    response = client.submit_job(job_id, payload)
    _print_response(response)

    session.last_job = SubmittedJob(job_id=job_id, payload=payload, language=language)
    print(f"\n  已记录为“上次任务”: job_id={job_id}（菜单 3/4/5/6 可直接复用）")


def action_query(client: JudgeClient, session: CliSession) -> None:
    print("\n--- 查询任务（GET /judge_api/jobs/{job_id}）---")
    default_id = session.last_job.job_id if session.last_job else ""
    job_id = _resolve_job_id(default=default_id)

    response = client.query_job(job_id)
    _print_response(response, show_job_summary=True)


def action_poll(client: JudgeClient, session: CliSession) -> None:
    print("\n--- 自动轮询任务 ---")
    default_id = session.last_job.job_id if session.last_job else ""
    job_id = _resolve_job_id(default=default_id)

    cfg = client.config
    print(
        f"  轮询间隔 {cfg.poll_interval:g} 秒；连续失败退避上限 "
        f"{cfg.poll_retry_max_interval:g} 秒；"
        f"查询 {job_id}，按 Ctrl+C 可随时手动停止轮询。"
    )
    controller = PollController()
    result: PollResult = client.poll_job(
        job_id, controller=controller, on_event=_print_poll_event
    )

    print()
    print("  轮询结束")
    print(f"  结束原因: {result.message}")
    print(f"  查询次数: {result.rounds}    耗时: {result.elapsed:.2f} 秒")
    print(f"  最后已知状态: {result.last_status or '（尚无）'}")
    print("  评测结果 result:")
    _print_result(result.last_result)
    if result.outcome == "stopped" and result.last_status in contract.ACTIVE_STATUSES:
        print("  提示: 任务仍在判题机侧继续执行，可稍后用菜单 3 查询，或用菜单 4 继续轮询。")


def action_repeat_submit(client: JudgeClient, session: CliSession) -> None:
    print("\n--- 使用相同 ID 重复提交（同一 job_id + 完全相同的请求体）---")
    job = session.last_job
    if job is None:
        job_id = _resolve_job_id(allow_generate=True)
        payload = _build_payload_interactive(client, contract.LANG_PYTHON3)
        print("\n  当前没有“上次任务”，先提交一次作为基准：")
        first = client.submit_job(job_id, payload)
        _print_response(first)
        session.last_job = SubmittedJob(job_id, payload, contract.LANG_PYTHON3)
        job = session.last_job
    else:
        label = contract.LANGUAGE_DISPLAY.get(job.language, job.language)
        print(f"  复用上次任务: job_id={job.job_id}（{label}，请求体保持完全一致）")

    print("\n  再次提交相同 job_id 与相同请求体：")
    response = client.submit_job(job.job_id, copy.deepcopy(job.payload))
    _print_response(response)
    if response.status_code == 200:
        print("\n  结论: 判题机识别为同一任务的幂等重放（200 OK），未创建重复任务。")
    elif response.status_code == 202:
        print("\n  结论: 判题机重新受理了该任务（202 Accepted）。")
    else:
        print("\n  提示: 未收到预期的 200/202，请结合状态码说明检查原因。")


def _make_different_payload(payload: dict[str, Any], language: str) -> dict[str, Any]:
    """在同一 job_id 下构造内容不同的请求体：只改动 source_code。"""
    changed = copy.deepcopy(payload)
    source = changed["source_code"]
    if language == contract.LANG_CPP17:
        comment = "// resubmit-different: same job_id, new source content"
    else:
        comment = "# resubmit-different: same job_id, new source content"
    if not source.endswith("\n"):
        source += "\n"
    changed["source_code"] = source + comment + "\n"
    # 仍然严格校验四字段，防止任何多余字段
    return contract.build_put_payload(**changed)


def action_conflict_submit(client: JudgeClient, session: CliSession) -> None:
    print("\n--- 使用相同 ID 提交不同内容（同一 job_id + 修改后的 source_code）---")
    job = session.last_job
    if job is None:
        job_id = _resolve_job_id(allow_generate=True)
        payload = _build_payload_interactive(client, contract.LANG_PYTHON3)
        print("\n  当前没有“上次任务”，先提交基准内容：")
        first = client.submit_job(job_id, payload)
        _print_response(first)
        session.last_job = SubmittedJob(job_id, payload, contract.LANG_PYTHON3)
        job = session.last_job
    else:
        label = contract.LANGUAGE_DISPLAY.get(job.language, job.language)
        print(f"  复用上次任务: job_id={job.job_id}（{label}）")

    modified = _make_different_payload(job.payload, job.language)
    print("\n  保持 job_id 不变，仅修改 source_code 后再次提交：")
    response = client.submit_job(job.job_id, modified)
    _print_response(response)
    if response.status_code == 409:
        print("\n  结论: 同一 job_id 已绑定其他内容，判题机拒绝覆盖（409 Conflict）。")
    elif response.status_code in (200, 202):
        print("\n  提示: 判题机未返回 409，请核对服务端实现或 CONTRACT.md 的冲突规则。")
    else:
        print("\n  提示: 未收到预期的 409，请结合状态码说明检查原因。")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def _run_action(action: Callable[[], None]) -> None:
    try:
        action()
    except CliInputError as exc:
        print(f"\n  操作未完成: {exc}")
    except (contract.PayloadValidationError, contract.JobIdError) as exc:
        print(f"\n  操作未完成: {exc}")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="YogduOJ 判题机接单层 —— 虚拟 HTTP 客户端（模拟网站发送评测请求）"
    )
    parser.add_argument("--base-url", default=None, help="判题机服务地址（覆盖 JUDGE_API_BASE_URL / 默认配置）")
    parser.add_argument("--timeout", type=float, default=None, help="单次请求超时秒数（覆盖 JUDGE_API_TIMEOUT）")
    parser.add_argument("--poll-interval", type=float, default=None, help="轮询间隔秒数，最小 0.2（覆盖 JUDGE_API_POLL_INTERVAL）")
    parser.add_argument("--poll-max-wait", type=float, default=None, help="单次自动轮询最长等待秒数（默认不限时）")
    return parser


def main(argv: list[str] | None = None) -> int:
    _force_utf8_stdio()
    args = build_arg_parser().parse_args(argv)

    try:
        config = config_module.load_config(
            base_url=args.base_url,
            request_timeout=args.timeout,
            poll_interval=args.poll_interval,
            poll_max_wait=args.poll_max_wait,
        )
    except ValueError as exc:
        print(f"配置错误: {exc}")
        return 2

    client = JudgeClient(config)
    session = CliSession()

    try:
        while True:
            _print_menu(config, session)
            choice = _ask("请选择操作 [1-7]")
            if choice == "1":
                _run_action(lambda: action_submit(client, session, contract.LANG_PYTHON3))
            elif choice == "2":
                _run_action(lambda: action_submit(client, session, contract.LANG_CPP17))
            elif choice == "3":
                _run_action(lambda: action_query(client, session))
            elif choice == "4":
                _run_action(lambda: action_poll(client, session))
            elif choice == "5":
                _run_action(lambda: action_repeat_submit(client, session))
            elif choice == "6":
                _run_action(lambda: action_conflict_submit(client, session))
            elif choice == "7":
                print("\n已退出虚拟 HTTP 客户端。")
                return 0
            else:
                print("\n  无效选择，请输入 1-7 之间的数字。")
    except (CliExit, KeyboardInterrupt):
        print("\n已退出虚拟 HTTP 客户端。")
        return 0
    except contract.JobIdError as exc:
        print(f"\n操作未完成: {exc}")
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
