# YogduOJ 判题机接单层 —— 虚拟 HTTP 客户端

## 一、项目用途

在网站尚未完成时，用来模拟网站按 **CONTRACT.md v1.1** 向判题机发送评测请求的独立 Python 客户端。

- 只做 HTTP 交互：`PUT` 发单、`GET` 查单、自动轮询、命令行菜单。
- **不包含**任何判题机服务端逻辑，也不做真实编译、执行、题包下载或沙箱。
- 与判题机服务端代码完全独立，可直接删除本目录而不影响其他模块。
- 仅通过 HTTP 与判题机通信，不导入服务端代码、不访问服务端数据库、不依赖网站前端。

---

## 二、目录结构

```
judge-client-tests/
├── config.py                    # 集中配置：服务地址、Token、请求超时、轮询间隔
├── acceptance.py                # 一键端到端验收脚本（mock / live / auto 三模式）
├── requirements.txt             # 依赖：requests
├── README.md                    # 本说明
├── MERGE_GUIDE.md               # 合并交付说明（目录职责、接口依赖、合并结构与测试命令）
├── client/
│   ├── __init__.py
│   ├── contract.py              # 契约常量（路径/字段/状态码/状态/语言/默认 metadata）
│   ├── api.py                   # HTTP 传输层：PUT/GET、Bearer Token、异常归一化
│   ├── poller.py                # 自动轮询：状态推进、退避重试、手动停止
│   └── judge_client.py          # 客户端门面 JudgeClient + 命令行菜单入口
├── samples/
│   ├── hello_py3.py             # Python3 示例源码（CLI 默认）
│   └── hello_cpp17.cpp          # C++17 示例源码（CLI 默认）
├── testdata/                    # 验收脚本用测试数据（真实 A+B 题包与源码）
│   ├── cases.json               # 语言 → 源码 / metadata / 题包 ZIP / bundle_url 映射
│   ├── bundles/aplusb-1.zip     # 测试题包（用于计算真实 bundle_sha256）
│   ├── python3/a_plus_b.py
│   └── cpp17/a_plus_b.cpp
└── tests/
    ├── mock_judge_server.py     # 仅验收用的本地契约桩服务（测试替身，非判题机服务端）
    └── test_client.py           # 30 项自动化测试（含验收脚本三模式行为测试）
```

---

## 三、Python 环境要求与依赖安装

- Python 3.9+（已在 Python 3.13 / Windows 验证）
- 依赖：`requests`

```bash
cd judge-client-tests
python -m pip install -r requirements.txt
```

---

## 四、配置方式（全部集中在 `config.py`）

优先级：**启动参数 > 环境变量 > `config.py` 默认值**。

| 配置项 | 默认值 | 环境变量 | 启动参数 | 说明 |
| --- | --- | --- | --- | --- |
| 判题机服务地址 | `http://127.0.0.1:5001` | `JUDGE_API_BASE_URL` | `--base-url` | 末尾 `/` 会自动去掉 |
| 服务 Token | 无（空） | `JUDGE_API_TOKEN` | —（不提供命令行参数，避免 Token 进入进程列表/历史） | 仅放在 `Authorization: Bearer <token>` 请求头；**代码中不硬编码** |
| 请求超时 | `5.0` 秒 | `JUDGE_API_TIMEOUT` | `--timeout` | 同时用作连接超时与读取超时 |
| 轮询间隔 | `2.0` 秒 | `JUDGE_API_POLL_INTERVAL` | `--poll-interval` | 下限 `0.2` 秒，防止过快反复请求 |
| 失败退避上限 | `30.0` 秒 | `JUDGE_API_POLL_MAX_INTERVAL` | — | 超时/503 时指数退避的最大间隔 |
| 单次轮询最长等待 | 不限时 | `JUDGE_API_POLL_MAX_WAIT` | `--poll-max-wait` | 仅用于调试/自动化；正常使用不限时，直到 FINISHED 或手动停止 |

设置示例：

```bash
# Git Bash / Linux / macOS
export JUDGE_API_BASE_URL=http://127.0.0.1:5001
export JUDGE_API_TOKEN=your-service-token
```

```powershell
# PowerShell
$env:JUDGE_API_BASE_URL = "http://127.0.0.1:5001"
$env:JUDGE_API_TOKEN = "your-service-token"
```

说明：

- 未配置 Token 时客户端仍可运行，但请求不带 `Authorization` 头，判题机通常会返回 `401`。
- 为保障本地/内网直连，HTTP 会话关闭了系统环境代理读取（`Session.trust_env = False`）。
- Token 在界面中只显示掩码（`Bearer ****末4位`），不会打印完整值。

---

## 五、客户端启动方式

```bash
cd judge-client-tests
python client/judge_client.py
# 或者
python -m client.judge_client
```

可选参数（覆盖配置）：

```bash
python client/judge_client.py --base-url http://127.0.0.1:5001 --timeout 5 --poll-interval 2
```

启动后显示主菜单：

```
1. 提交 Python3 评测任务
2. 提交 C++17 评测任务
3. 查询任务
4. 自动轮询任务
5. 使用相同 ID 重复提交
6. 使用相同 ID 提交不同内容
7. 退出
```

交互约定：

- 源码路径留空 → 使用内置示例（`samples/hello_py3.py` 或 `samples/hello_cpp17.cpp`）；也可输入任意本地源码文件路径。
- `job_id` 留空（菜单 1/2/5/6）→ 自动生成小写连字符 UUID v4（`xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx`）；也可手工输入指定 ID。
- 菜单 3/4 的 `job_id` 留空 → 沿用本次会话“上次任务”的 ID。
- `bundle_url` 留空 → 使用默认占位地址 `https://bundles.example.invalid/bundles/<sha256>.zip`。
- 自动轮询时按 **Ctrl+C** 可随时手动停止轮询，客户端会保留并展示最后已知状态，不会退出程序。

---

## 六、使用示例

以下为在本地契约桩服务（`tests/mock_judge_server.py`）上实际运行的真实输出节选。

### 1) 菜单 1：提交 Python3 任务

```
请选择操作 [1-7]: 1

--- 提交 Python3 评测任务（PUT /judge_api/jobs/{job_id}）---
job_id（留空自动生成小写连字符 UUID）: 0725d027-c677-4094-b3f6-924018f8fc17
Python3 源码文件路径（留空使用内置示例 samples/hello_py3.py）:
bundle_url（留空使用默认占位地址） [https://bundles.example.invalid/bundles/03c5d5...c65b.zip]:
  已读取源码: ...\judge-client-tests\samples\hello_py3.py（197 字符）
  语言: Python3
  请求体字段: source_code, metadata, bundle_sha256, bundle_url
  metadata: {"language": "python3"}
  bundle_sha256: 03c5d568f957576d30ba7e8caa910d894d0b2b29ba3f27e205573c0b9828c65b
  bundle_url: https://bundles.example.invalid/bundles/03c5d568...c65b.zip

  请求: PUT http://127.0.0.1:5001/judge_api/jobs/0725d027-c677-4094-b3f6-924018f8fc17
  HTTP 状态码: 202 Accepted    耗时: 2 ms
  说明: 任务已受理并进入队列（202 Accepted）
  服务器响应:
    {
      "job_id": "0725d027-c677-4094-b3f6-924018f8fc17",
      "status": "QUEUED",
      "result": null
    }

  已记录为“上次任务”: job_id=0725d027-c677-4094-b3f6-924018f8fc17（菜单 3/4/5/6 可直接复用）
```

### 2) 菜单 3：查询任务

```
请选择操作 [1-7]: 3

--- 查询任务（GET /judge_api/jobs/{job_id}）---
job_id（留空沿用上次任务） [0725d027-c677-4094-b3f6-924018f8fc17]:

  请求: GET http://127.0.0.1:5001/judge_api/jobs/0725d027-c677-4094-b3f6-924018f8fc17
  HTTP 状态码: 200 OK    耗时: 1 ms
  说明: 查询成功，响应中包含任务状态与 result（200 OK）
  任务状态: QUEUED
  评测结果 result:
    （暂无：result 为 null 或缺失，任务尚未产生结果）
  服务器响应:
    {
      "job_id": "0725d027-c677-4094-b3f6-924018f8fc17",
      "status": "QUEUED",
      "result": null
    }
```

### 3) 菜单 4：自动轮询直到 FINISHED

```
请选择操作 [1-7]: 4

--- 自动轮询任务 ---
job_id（留空沿用上次任务） [0725d027-c677-4094-b3f6-924018f8fc17]:   轮询间隔 0.2 秒；连续失败退避上限 30 秒；查询 0725d027-c677-4094-b3f6-924018f8fc17，按 Ctrl+C 可随时手动停止轮询。
  [第 1 次查询] HTTP 200 OK → 任务状态: RUNNING，0.2 秒后再次查询…
  [第 2 次查询] HTTP 200 OK → 任务状态: FINISHED（终态）

  轮询结束
  结束原因: 任务已评测完成（FINISHED），轮询结束
  查询次数: 2    耗时: 0.22 秒
  最后已知状态: FINISHED
  评测结果 result:
    {
      "verdict": "AC",
      "diagnostics": {
        "compile_log": null,
        "runtime_error": null
      }
    }
```

503 时保留已知状态并退避重试（真实输出节选，`--poll-interval 0.2`、退避上限 0.8 秒）：

```
  [第 1 次查询] HTTP 200 OK → 任务状态: RUNNING，0.2 秒后再次查询…
  [第 2 次查询] HTTP 503 Service Unavailable：判题机暂时不可用，可稍后重试（503 Service Unavailable）
      保留已知状态: RUNNING；0.2 秒后重试…
  [第 3 次查询] HTTP 503 Service Unavailable：判题机暂时不可用，可稍后重试（503 Service Unavailable）
      保留已知状态: RUNNING；0.4 秒后重试…
  [第 4 次查询] HTTP 200 OK → 任务状态: RUNNING，0.2 秒后再次查询…
  ...
  [第 9 次查询] HTTP 200 OK → 任务状态: FINISHED（终态）

  轮询结束
  结束原因: 任务已评测完成（FINISHED），轮询结束
```

读取超时（已连接但判题机未在超时时间内响应）时对应显示为：

```
  [第 2 次查询] 请求超时：判题机在 5 秒内未响应，本次未获得任何结果
      保留已知状态: RUNNING；0.4 秒后重试…
```

手动停止（Ctrl+C，真实输出节选）：

```
  [第 1 次查询] HTTP 200 OK → 任务状态: RUNNING，0.2 秒后再次查询…
  [第 2 次查询] HTTP 200 OK → 任务状态: RUNNING，0.2 秒后再次查询…

  轮询结束
  结束原因: 轮询已手动停止，保留最后已知状态
  查询次数: 3    耗时: 0.42 秒
  最后已知状态: RUNNING
  评测结果 result:
    （暂无：result 为 null 或缺失，任务尚未产生结果）
  提示: 任务仍在判题机侧继续执行，可稍后用菜单 3 查询，或用菜单 4 继续轮询。
```

### 4) 菜单 5 / 6：同 ID 重复提交 与 同 ID 不同内容

```
请选择操作 [1-7]: 5

--- 使用相同 ID 重复提交（同一 job_id + 完全相同的请求体）---
  复用上次任务: job_id=3a227474-e0cb-461f-bedf-e8f1f48bbd11（Python3，请求体保持完全一致）

  再次提交相同 job_id 与相同请求体：

  请求: PUT http://127.0.0.1:5001/judge_api/jobs/3a227474-e0cb-461f-bedf-e8f1f48bbd11
  HTTP 状态码: 200 OK    耗时: 1 ms
  说明: 重复提交且内容一致：任务已存在，判题机幂等返回（200 OK）
  ...
  结论: 判题机识别为同一任务的幂等重放（200 OK），未创建重复任务。

请选择操作 [1-7]: 6

--- 使用相同 ID 提交不同内容（同一 job_id + 修改后的 source_code）---
  复用上次任务: job_id=3a227474-e0cb-461f-bedf-e8f1f48bbd11（Python3）

  保持 job_id 不变，仅修改 source_code 后再次提交：

  请求: PUT http://127.0.0.1:5001/judge_api/jobs/3a227474-e0cb-461f-bedf-e8f1f48bbd11
  HTTP 状态码: 409 Conflict    耗时: 1 ms
  说明: 冲突：同一 job_id 已存在，且本次提交内容不同（409 Conflict）
  ...
  结论: 同一 job_id 已绑定其他内容，判题机拒绝覆盖（409 Conflict）。
```

> 若当前会话还没有“上次任务”，菜单 5 / 6 会先引导提交一次基准内容（选择语言、源码、bundle_url），再自动执行重复提交或冲突提交。

---

## 七、契约实现要点

### PUT `/judge_api/jobs/{job_id}`

- 请求头：`Authorization: Bearer <token>`（有 Token 时）、`Accept: application/json`、`Content-Type: application/json`
- 请求体 **严格只包含四个字段**，构造时校验，多余或缺失字段会直接拒绝发送：

| 字段 | 说明 |
| --- | --- |
| `source_code` | 源码文本（非空字符串） |
| `metadata` | JSON 对象，必填 `language`，取 `"python3"` 或 `"cpp17"`；客户端默认只发 `{"language": "..."}` |
| `bundle_sha256` | 64 位小写十六进制 SHA-256（CLI 虚拟占位：取源码 UTF-8 字节的 SHA-256；`testdata` 验收用真实题包 ZIP 的摘要） |
| `bundle_url` | `http(s)://` 开头的题包地址（CLI 默认占位地址 `https://bundles.example.invalid/bundles/<sha256>.zip`） |

状态码识别：

| 状态码 | 客户端展示的含义 | 是否 2xx |
| --- | --- | --- |
| `202 Accepted` | 任务已受理并进入队列 | 是 |
| `200 OK` | 相同内容重复提交，判题机幂等返回 | 是 |
| `400 Bad Request` | job_id 或请求体不合法 | 否 |
| `401 Unauthorized` | Token 缺失或错误 | 否 |
| `409 Conflict` | 同 job_id 但内容不同 | 否 |
| `503 Service Unavailable` | 判题机暂时不可用，可稍后重试 | 否 |

### GET `/judge_api/jobs/{job_id}`

| 状态码 | 客户端展示的含义 |
| --- | --- |
| `200 OK` | 展示任务状态 `status` 与 `result` |
| `400 Bad Request` | job_id 不合法 |
| `401 Unauthorized` | Token 缺失或错误 |
| `404 Not Found` | 任务不存在 |
| `503 Service Unavailable` | 判题机暂时不可用 |

### 响应体结构（CONTRACT v1.1 §2.2 ~ §2.5）

- 任务响应统一为 `{"job_id": ..., "status": "QUEUED" | "RUNNING" | "FINISHED", "result": null | 结果对象}`；`202` 首次接单时 `status=QUEUED`、`result=null`，`200` 返回已有任务当前状态与结果。
- 终态 `result` 仅含 `verdict`（`AC`/`WA`/`CE`/`RE`/`TLE`/`MLE`/`SYSTEM_ERROR`）与 `diagnostics`（`compile_log`、`runtime_error`）；`QUEUED` / `RUNNING` 时 `result=null`。
- 错误体统一为 `{"error": {"code": "...", "message": "..."}}`；客户端在状态码说明之外额外显示 `错误码` 与 `错误信息`，并保留原始响应体打印。

### 自动轮询策略（`client/poller.py`）

1. 首次立即查询，不等待。
2. 状态为 `QUEUED` / `RUNNING` → 等待 `poll_interval` 秒后再查；两次查询间隔不低于 `0.2` 秒，不会快速反复请求。
3. 状态为 `FINISHED` → 停止轮询，展示最终 `result`。
4. 请求超时、网络异常、HTTP 503（以及契约未定义的其他 5xx/429）→ **保留最后已知状态**，按 `poll_interval × 2^(连续失败次数-1)` 指数退避重试，封顶 `poll_retry_max_interval`。
5. HTTP 400 / 401 / 404，或 200 但 `status` 缺失/无法识别 → 停止轮询并报告原因（避免盲目死循环）。
6. 手动停止：CLI 中按 Ctrl+C；代码中可传 `PollController` 并在其它线程调用 `stop()`，或直接设置 `stop_event`。停止后返回 `PollResult(outcome="stopped")`，其中 `last_status` / `last_result` 即最后已知状态与结果。

### 网络异常处理

`timeout` / `connection` / `network` 三类异常统一转换为 `ApiResponse`（`status_code=None`、`error_kind` 有值），**不会抛出未捕获异常**：

- 连接被拒绝、连接超时 → `connection`：`无法连接判题机服务（地址）：连接被拒绝或连接超时，请确认服务已启动、地址与端口正确`
- 已连接但读取响应超时 → `timeout`：`请求超时：判题机在 N 秒内未响应`
- 其它 `RequestException` → `network`：`网络异常：…`

---

## 八、契约对齐说明（已按 CONTRACT.md v1.1 核对）

已对照 `CONTRACT.md v1.1`（2026-12-15，`C:/Users/HP/WPSDrive/683220951_2/WPS云盘/大创/CONTRACT(1).md`）逐项核对客户端，全部契约字面量集中在 `client/contract.py`：

| 项目 | 契约 v1.1 要求 | 客户端实现 |
| --- | --- | --- |
| 接口路径 | `PUT/GET /judge_api/jobs/{job_id}` | `JOB_PATH_TEMPLATE` |
| job_id | 小写连字符 UUID `^[0-9a-f]{8}-...-[0-9a-f]{12}$` | 自动生成 UUID v4；合法性由服务端判定（非法 ID 返回 400） |
| PUT 请求体 | 仅 `source_code`、`metadata`、`bundle_sha256`、`bundle_url` 四字段 | 构造时严格校验，缺失/多余字段拒绝发送 |
| `metadata` | 必填 `metadata.language`，首版 `cpp17` / `python3` | 默认仅发 `{"language": "..."}`，不添加契约外字段 |
| `bundle_sha256` | 64 位小写十六进制 | 正则校验；CLI 占位取源码摘要，`testdata` 取真实题包 ZIP 摘要 |
| 鉴权 | `Authorization: Bearer <令牌>` | 有 Token 时添加；Token 只从 `JUDGE_API_TOKEN` / 显式参数读取，不硬编码 |
| `status` | `QUEUED` / `RUNNING` / `FINISHED` | 解析 `status`（兼容 `state` 回退），未知状态停止轮询并报告 |
| `result` | 仅 `verdict` + `diagnostics{compile_log, runtime_error}`；未结束为 `null` | 原样展示；验收断言结构 |
| 状态码语义 | 200/202/400/401/404/409/503 全部覆盖 | 每码都有中文说明；`5xx/429` 轮询按暂时性故障退避 |
| 错误体 | `{"error": {"code", "message"}}` | 展示错误码/错误信息并保留原始体；验收断言结构 |
| 503 / 超时 | 保留已知状态稍后再查 | 轮询指数退避、保留最后已知状态；不崩溃 |
| 幂等比较 | 四字段值比较，键序/空白不影响 | `test_02`、验收 B3 用键序打乱验证返回 200 |
| 终态后操作 | GET 仍 200、同内容 PUT 仍 200 且结果不变 | 验收 D3 验证 `FINISHED` 后同内容 PUT 返回 200 且 `result` 不变 |

**仍需注意的差异/假设（客户端不越权实现）：**

1. **CLI 的 `bundle_sha256` / `bundle_url` 是占位值**：交互菜单没有真实题包，取源码 UTF-8 字节 SHA-256 和占位域名，仅保证格式合法；服务端本期不下载题包，不影响接单层联调。验收脚本改用 `testdata/bundles/aplusb-1.zip` 的真实 ZIP 摘要。
2. **`metadata` 额外字段**：契约把额外字段处理列为待确认；客户端严格只发 `language`，不擅自添加时间/内存限制。
3. **`Retry-After`**：契约明确不要求返回；客户端固定用自身轮询间隔与退避上限，不读取该响应头。
4. **状态码具体 `code` 值**：契约未定义正式错误码枚举，客户端只展示不据此分支（分支只看 HTTP 状态码）。
5. **请求体未知字段**：契约实现建议服务端忽略；客户端自身不发送任何契约外字段。

---

## 九、自动化测试（Mock / Live / Auto）

### 三种测试模式的明确语义

| 模式 | 连接对象 | 行为 | 结果标注 |
| --- | --- | --- | --- |
| `--mode mock` | 只用内嵌 Mock 测试桩（随机本地端口） | 永远不连接外部服务；注入 503 / 超时 / 故障场景 | 开头和汇总都打印“mock（内嵌 Mock 测试桩，非真实判题机）” |
| `--mode live` | 只连接 `--base-url` / `JUDGE_API_BASE_URL` 指定服务 | 连接失败直接退出码 `2`，**绝不自动切换 Mock**；503 注入类检查 SKIP | 汇总打印“live（真实判题机 <地址>）” |
| `--mode auto` | 先探测指定服务是否可达 | 可达 → 按 live 执行；不可达 → 回退内嵌 Mock 桩，并明确提示“以下结果不代表真实服务” | 汇总按实际执行方式标注 mock 或 live |

> 汇报测试结果时请带上模式：Mock 桩通过只代表客户端与测试桩行为，不等于真实服务端联调通过。

### 1) 一键端到端验收脚本 `acceptance.py`

```bash
cd judge-client-tests
python acceptance.py                 # auto：判题机可达则测真实服务，否则回退内嵌 Mock 桩（会明确提示）
python acceptance.py --mode mock     # 强制用 Mock 桩（不启动真实判题机也能跑）
python acceptance.py --mode live --base-url http://127.0.0.1:5001   # 只测真实判题机（Token 取 JUDGE_API_TOKEN）
```

脚本逐项打印 `[PASS]/[FAIL]/[SKIP]` 与汇总，全部通过退出码 `0`，有 FAIL 退出码 `1`；`live` 模式连不上判题机退出码 `2`。检查项包括：测试数据四字段与真实 ZIP SHA-256、UUID v4、PUT 202、GET 200 状态解析、自动轮询到 FINISHED 并校验 `result` 结构、`FINISHED` 后同内容 PUT（D3）、同 ID 同内容 200、键序打乱 200（B3）、同 ID 异内容 409、20 并发 PUT 幂等（E1：1 个 202 + 19 个 200）、400/401/404/503、不可用地址不崩溃、轮询抗 503 保留状态并退避、手动停止保留已知状态。

最近运行结果：

```
# python acceptance.py --mode mock
验收模式: mock（内嵌 Mock 测试桩，非真实判题机；结果只代表测试桩行为）
验收汇总: PASS=21  FAIL=0  SKIP=0
验收结果: 全部通过

# python acceptance.py --mode live --base-url <独立测试桩>（模拟服务端）
验收模式: live（真实判题机 http://127.0.0.1:<port>）
验收汇总: PASS=18  FAIL=0  SKIP=2   # 跳过：503 注入、故障轮询

# 成员 A 真实服务端（YogduOJ-Judge，2026-12-28 已联调通过）
# JUDGE_API_TOKEN=dev-token python acceptance.py --mode live --base-url http://10.31.25.3:5001 --poll-timeout 60
验收模式: live（真实判题机 http://10.31.25.3:5001）
验收汇总: PASS=18  FAIL=0  SKIP=2   # 跳过：503 注入、故障轮询
验收结果: 全部通过（退出码 0）
```

`testdata/` 说明：`cases.json` 把语言映射到源码文件、`metadata`、题包 ZIP 与 `bundle_url`；`acceptance.py` 读取源码和 `testdata/bundles/aplusb-1.zip` 字节后计算真实 ZIP 的 SHA-256，按契约四字段构造请求体。

### 2) 单元 / 集成测试

```bash
cd judge-client-tests
python tests/test_client.py -v
```

测试会在进程内启动临时端口的契约桩服务（`tests/mock_judge_server.py`），再用真实 HTTP 请求驱动客户端、CLI 子进程与验收脚本三模式。**该桩服务只是测试替身，不是判题机服务端实现。**

最近一次运行结果（Windows / Python 3.13 / requests 2.34.2）：

```
Ran 30 tests in 25.9s

OK
```

验收标准与测试对应关系：

| 验收标准 | 对应测试 |
| --- | --- |
| 1. 成功发送 PUT 请求 | `test_01`（并校验服务端收到的字段仅有契约四项） |
| 2. GET 查询任务 | `test_08`（QUEUED → RUNNING → FINISHED + result）、`test_09` |
| 3. 正确显示不同 HTTP 状态码 | `test_01`~`test_06`、`test_09`、`test_22`~`test_25`（202/200/400/401/404/409/503 及 CLI 展示） |
| 4. 自动轮询直到 FINISHED | `test_12`（含间隔断言：3 次 GET 间隔均 ≥ 0.2s）、`test_13`（503 保留 RUNNING 并退避）、`test_14`（超时重试） |
| 5. 同一个 job_id 重复提交 | `test_02`（含键序打乱 200）、`test_23`（CLI 菜单 5） |
| 6. 同一个 job_id 提交不同内容 | `test_03`（409）、`test_23` / `test_24`（CLI 菜单 6，含无上次任务场景） |
| 7. 判题机不可用时不崩溃 | `test_19`（关闭端口：PUT/GET/轮询均无异常）、`test_20`（读取超时）、`test_25`（CLI 下不可用地址） |
| 8. 客户端与服务端代码独立 | 全部代码位于 `judge-client-tests/`，未触碰工作区外任何文件 |

其他覆盖：`test_07`（额外/缺失字段、非法 metadata/sha/url 等 11 种非法请求体本地拒绝且不发请求）、`test_10`（UUID 小写连字符 v4）、`test_11`（Python3 / C++17 默认 payload 与 metadata.language 校验）、`test_15`/`test_16`/`test_18`（手动停止、Ctrl+C 等价处理、启动前已停止不发请求）、`test_17`（轮询遇 404/401/400/未知状态停止）、`test_21`（配置默认值与环境变量/显式参数优先级）、`test_24`（C++17 示例与自动生成 ID）、`test_26`（非法 job_id 本地拒绝不发请求）、`test_27`~`test_30`（live 连不上退出码 2 不回退 Mock、auto 回退明确标注、mock 强制桩、live 可达服务正常执行）。并发幂等（E1）在 `acceptance.py` 中验证。

### 手工配合桩服务体验

终端 A（桩服务，仅用于体验；有真实判题机时跳过）：

```bash
python tests/mock_judge_server.py --port 5001 --token test-token
```

终端 B（客户端）：

```bash
export JUDGE_API_BASE_URL=http://127.0.0.1:5001
export JUDGE_API_TOKEN=test-token
python client/judge_client.py --poll-interval 0.2
```

桩服务可选参数：`--running-after`、`--finish-after`（控制状态推进速度）、`--fail-next N`（前 N 个请求返回 503）、`--latency 秒`（模拟响应慢）、`--verbose`。

---

## 十、常见错误处理

| 现象 | 可能原因 | 处理方式 |
| --- | --- | --- |
| `无响应（无法连接判题机）` / `连接被拒绝或连接超时` | 服务端未启动、地址/端口错误，或 `live` 模式指向了未监听端口 | 确认服务已监听（如 `http://127.0.0.1:5001`）；检查 `JUDGE_API_BASE_URL` / `--base-url`；无服务端时改用 `--mode mock` |
| `HTTP 401 Unauthorized` | 未设置 `JUDGE_API_TOKEN`、Token 错误，或服务端未配置 `JUDGE_TOKEN` | 客户端设置 `JUDGE_API_TOKEN`；按服务端约定对齐（契约建议本地默认 `dev-token`） |
| `HTTP 400 Bad Request` | `job_id` 不是小写连字符 UUID；字段缺失/非法；`metadata.language` 非 `python3`/`cpp17`；服务端校验更严格 | 按 CONTRACT v1.1 检查请求体；客户端本地校验会先阻止多数非法请求体 |
| `HTTP 409 Conflict` | 同一 `job_id` 已绑定不同内容 | 同一任务必须保持四字段完全一致；主动重判请生成新 UUID |
| `HTTP 404 Not Found` | 查询的 `job_id` 不存在，或误用了测试桩 / 其他服务实例 | 确认 `job_id` 属于当前服务实例；重新提交或查询正确地址 |
| `HTTP 503 Service Unavailable` | 判题机暂时不可用 | 客户端轮询会自动保留已知状态并指数退避重试；单次 PUT 可稍后重试 |
| `请求超时` | 服务端响应慢或网络不通 | 检查服务端状态；适当调大 `JUDGE_API_TIMEOUT` / `--timeout` |
| `验收模式: mock` 却以为在测真实服务 | auto 未探测到服务而回退，或手工选了 mock | 看开头/汇总的模式标注；要测真实服务用 `--mode live --base-url <地址>`，连不上会退出码 2 |
| 轮询一直不结束 | 任务长期处于 `QUEUED`/`RUNNING`，或服务端未推进状态 | Ctrl+C 可手动停止并保留最后状态；服务端恢复后可用菜单 3/4 继续；脚本调试可用 `--poll-max-wait` |
| 端口 5001 被占用（手工启动测试桩时） | 已有进程占用 | 更换 `--port`，并同步修改客户端 `JUDGE_API_BASE_URL` |
| 中文乱码 / 编码报错 | Windows 终端编码不一致 | 使用 `PYTHONUTF8=1`（PowerShell：`$env:PYTHONUTF8="1"`）；CLI 已内部强制 UTF-8 输出 |

---

## 十一、当前未完成的工作

1. **已与成员 A 真实服务端联调通过**（2026-12-28，`http://10.31.25.3:5001`，`JUDGE_TOKEN` 默认 `dev-token`）：`acceptance.py --mode live` 18 PASS / 0 FAIL / 2 SKIP，CLI 菜单提交→轮询实测通过。**503 已用服务端临时注入开关实测**（`JUDGE_INJECT_503_GET=2:2`，默认关闭）：轮询第 1 次 GET 得 `RUNNING`，第 2、3 次 GET 返回 `503 SERVICE_UNAVAILABLE`（统一错误体），客户端保留 `RUNNING` 并按 0.2s → 0.4s 退避重试，第 4 次恢复 `200` 并到 `FINISHED` + `AC`。标准 live 验收中 503 两项仍显示 SKIP（默认服务不返回 503，脚本无法自行注入），由 Mock 验收与上述临时注入验证共同覆盖。
2. **服务端 Token 约定**：CONTRACT v1.1 实现建议服务端从环境变量 `JUDGE_TOKEN` 读取、本地开发未设置时默认 `dev-token`；客户端对应变量为 `JUDGE_API_TOKEN`（联调时已确认一致）。
3. **CLI 的真实题包未接入**：交互菜单的 `bundle_sha256` / `bundle_url` 仍是占位值（源码摘要 + 占位域名）；`testdata` 验收已使用真实题包 ZIP 摘要。客户端不下载、不解析题包。
4. **`metadata` 仅内置 `language`**：契约只要求 `metadata.language`，CLI 不提供额外字段交互；如需额外字段（契约待确认项），可调用库接口传入自定义 `metadata`。
5. **单任务会话状态**：CLI 只在内存中记住“上次任务”用于菜单 5/6，不持久化历史；重启后需重新提交。
6. **服务端验收项不在本模块范围**：契约第 8 节 F1（手动造 `RUNNING` 后重启恢复）需要访问服务端数据库与进程，客户端脚本不涉及；E1 并发幂等已通过 HTTP 纳入 `acceptance.py`。
7. **未实现且按范围禁止的功能**：真实编译/执行/沙箱、题包下载、任务删除/取消、前端、AI 分析、判题机服务端。
