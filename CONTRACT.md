# YogduOJ 判题机 · 接口契约 v1

> 状态：草稿，待 zght 确认（2026-12-15）
>
> 本文件是判题机组接口的**唯一权威**。代码与本文件冲突时，以本文件为准。
> 改字段、状态码、状态名：**先改本文件，再通知对方，最后才改代码**。

---

## 0. 本期范围

本周只做**接单层**：PUT 发单、GET 查单、状态机、幂等、校验、鉴权、持久化、假 worker。

**本期不碰**：真实编译 / 执行 / 比对 / 题包下载 / 沙箱 / Docker / 前端。

---

## 1. 名词

| 名词 | 含义 |
|---|---|
| `job_id` | 任务单号。**由网站生成**后放进 URL，判题机不生成 |
| `status` | 任务进度：`QUEUED` / `RUNNING` / `FINISHED` |
| `verdict` | 评测结论：`AC` / `WA` / `CE` / `RE` / `TLE` / `MLE` / `SYSTEM_ERROR` |
| `result` | 任务结束后的结论块，未结束为 `null` |

**`status` 和 `verdict` 是两个字段**，不许合并。

---

## 2. 接口

基础地址（本地）：`http://127.0.0.1:5001`
所有请求/响应体均为 UTF-8 JSON，请求带 `Content-Type: application/json`。

### 2.1 鉴权（所有接口）

```http
Authorization: Bearer <token>
```

服务端 token 从环境变量 `JUDGE_TOKEN` 读，未设置时默认 `dev-token`。
**缺失或错误 → `401`。**

### 2.2 `PUT /judge_api/jobs/{job_id}` —— 发单

请求体（四个字段全部必填）：

| 字段 | 类型 | 约束 |
|---|---|---|
| `source_code` | string | 非空，UTF-8，≤ 65536 字节 |
| `metadata.language` | string | 枚举：`python3`、`cpp17` |
| `bundle_sha256` | string | 64 位小写十六进制（`^[0-9a-f]{64}$`） |
| `bundle_url` | string | `http://` 或 `https://` 开头的绝对 URL，≤ 2048 字符 |

未知字段：**忽略，不算错，不参与指纹。**

响应：

| 状态码 | 含义 | 响应体 |
|---|---|---|
| `202` | 新任务已收下、排队中 | `{job_id, status:"QUEUED", result:null}` |
| `200` | 同 `job_id`、同内容重发，返回现状（**不新建**） | `{job_id, status, result}` |
| `409` | 同 `job_id`、**不同内容**，不覆盖原任务 | 错误体（code=`JOB_CONFLICT`） |
| `400` | `job_id` 非法 或 请求体校验失败 | 错误体 |
| `401` | 未带令牌 / 令牌错误 | 错误体 |

`job_id` 格式：`^[A-Za-z0-9_-]{8,64}$`；不满足 → `400`，code=`INVALID_JOB_ID`。

### 2.3 `GET /judge_api/jobs/{job_id}` —— 查单

| 状态码 | 含义 | 响应体 |
|---|---|---|
| `200` | 查到 | `{job_id, status, result}` |
| `404` | 不存在 | 错误体（code=`NOT_FOUND`） |
| `400` | `job_id` 格式非法 | 错误体（code=`INVALID_JOB_ID`） |
| `401` | 未鉴权 | 错误体 |

任一时间点查到的 `status` 只能是 `QUEUED` / `RUNNING` / `FINISHED` 之一。

### 2.4 `result` 结构

任务为 `FINISHED` 时：

```json
{
  "verdict": "AC",
  "time_ms": 123,
  "memory_kb": 1024,
  "message": ""
}
```

`verdict` 必为第 1 节枚举之一；`message` 用于编译错误 / stderr，正常可为空串。
`QUEUED` / `RUNNING` 时 `result` 为 `null`。

### 2.5 错误体（所有 4xx 统一格式）

```json
{"error": {"code": "JOB_CONFLICT", "message": "job_id exists with different content"}}
```

错误码枚举：`INVALID_JOB_ID`、`UNAUTHORIZED`、`INVALID_BODY`、`JOB_CONFLICT`、`NOT_FOUND`。

---

## 3. 幂等

规则三条：

1. **同 `job_id` + 同内容** → 返回 `200` 与当前状态；不新建、不重置排队位置、不改 `created_at`。
2. **同 `job_id` + 不同内容** → 返回 `409`；原任务一字不动。
3. **判断“内容相同”只看四个字段的值**：`source_code`、`metadata.language`、`bundle_sha256`、`bundle_url`。键序、缩进、空白、未知额外字段都不影响。

指纹算法（两端必须一致）：

```python
canonical = {
    "source_code": source_code,
    "language": language,
    "bundle_sha256": bundle_sha256,
    "bundle_url": bundle_url,
}
text = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
fingerprint = hashlib.sha256(text.encode("utf-8")).hexdigest()
```

并发要求：20 个相同 `job_id` 的 PUT 同时打进来，数据库最终**恰好 1 条记录**，返回**恰好 1 个 202、19 个 200、0 个 409**。
实现手段不限（`BEGIN IMMEDIATE`、唯一索引、`ON CONFLICT DO NOTHING` 均可），结果必须满足。

---

## 4. 状态机

```
QUEUED ──→ RUNNING ──→ FINISHED
```

| 规则 | 说明 |
|---|---|
| 合法迁移 | `QUEUED → RUNNING`、`RUNNING → FINISHED` |
| 禁止跳级 | `QUEUED` 不能直接到 `FINISHED`，假 worker 也必须先 `RUNNING` |
| 终态 | `FINISHED` 不可迁出 |
| 终态后 `GET` | 仍 `200`，结果不变 |
| 终态后同内容 `PUT` | 仍 `200`，结果不变 |
| 重启恢复（唯一例外） | 服务启动时把残留的 `RUNNING` 刷回 `QUEUED`；不对外暴露 |

**任何异常都必须落到某个终态**，不能让任务永远停在 `RUNNING`。本期假 worker 不制造异常；枚举先定好。

---

## 5. 持久化

- 存储：SQLite，文件 `judge.db`（可用 `JUDGE_DB` 环境变量覆盖路径）。**不进 Git**。
- `job_id` 为主键。
- 保存**原始请求体**（重试时要原样重放）。
- 保存 `fingerprint`，用于第 3 节比较。
- 进程重启后任务不丢；启动时执行第 4 节的恢复。

---

## 6. 接缝：`judge(job) -> Result`

接单层与执行层之间的唯一接口：

```python
def judge(job) -> dict:
    """返回 {"verdict": str, "time_ms": int, "memory_kb": int, "message": str}"""
```

- 接单层只负责调用 `judge()`，不实现执行。
- **本期假 worker**：取 `QUEUED` → 改 `RUNNING` → 睡 1 秒 → 改 `FINISHED`，结果固定 `{"verdict": "AC", "time_ms": 0, "memory_kb": 0, "message": ""}`。
- 真实执行器下周按同签名实现，契约不变。

---

## 7. 验收清单（`acceptance.py` 至少覆盖）

通过 = 绿，失败 = 红。全部绿且退出码 0，才算本周完成。

| 编号 | 场景 | 期望 |
|---|---|---|
| A1 | 首次 PUT 合法请求 | `202`，`status=QUEUED`，`result=null` |
| A2 | 立刻 GET 同一 ID | `200`，`status=QUEUED` |
| B1 | 同 ID、同内容再 PUT | `200`（不是 202） |
| B2 | 同 ID、`source_code` 改一个字符再 PUT | `409`，code=`JOB_CONFLICT` |
| B3 | 同 ID，键序打乱 / 加空白 / 加未知字段，四字段值不变 | `200` |
| B4 | B2 之后 GET 原任务 | `200`，原内容与状态未被覆盖，库里仍只有 1 条 |
| C1 | GET 不存在的 `job_id` | `404`，code=`NOT_FOUND` |
| C2 | 不带 `Authorization` / 令牌错误 | `401`，code=`UNAUTHORIZED` |
| C3 | 非法 `job_id`（如 `a`、带空格、超长） | `400`，code=`INVALID_JOB_ID` |
| C4 | 缺字段 / 空 `source_code` / 非法 `language` / 非法 `bundle_sha256` | 均为 `400`，code=`INVALID_BODY` |
| D1 | 发单后轮询 GET 至 `FINISHED` | `verdict=AC`，`result` 四字段齐全，且经过过 `RUNNING` |
| D2 | `FINISHED` 后再 GET | `200`，结果与 D1 相同 |
| D3 | `FINISHED` 后同内容再 PUT | `200`，结果不变，不回到 `QUEUED` |
| E1 | 20 个并发 PUT，同 ID 同内容 | 恰好 1 个 `202`、19 个 `200`、0 个 `409` |
| E2 | E1 之后查询数据库 | 该 `job_id` 恰好 1 条记录 |
| F1 | 手动造一条 `RUNNING`，重启服务 | 该任务变回 `QUEUED`，随后能正常到 `FINISHED` |

脚本要求：

- 一条命令：`python acceptance.py`
- 自动清测试库、起服务、等端口、逐条跑、关服务
- 每条输出 `[绿] A1 ...` 或 `[红] A1 ...`，失败时打印“期望 vs 实际”
- 全绿退出码 `0`；有任何红退出码 `1`
- 除 F1 外不得读数据库做断言（只通过 HTTP 验证行为）；F1/E2 允许查库条数

---

## 8. 变更记录

| 日期 | 版本 | 改动 | 谁 |
|---|---|---|---|
| 2026-12-15 | v1.0 | 初稿：四字段、三状态、幂等三码、校验、16 条验收 | lhx |

---

## 9. 本期明确不做（避免范围膨胀）

- 真实编译、执行、比对、题包下载、沙箱
- 队列背压 `503 + Retry-After`（预留给下一阶段）
- 预签名 `bundle_url` 与令牌传递方式（待组长/网站组拍板，不阻塞本期）
- 题包格式冲突（`cases` vs `tests`、`answer` vs `output`）：另行登记，本期不涉及
