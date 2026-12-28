# YogduOJ 判题机（Judge）

本期只做**接单层**：收单、排队、状态回流、结果查询。真实编译 / 运行 / 比对留到下一阶段，通过 `judge(job)` 接缝接入。

- 接口契约：[`CONTRACT.md`](CONTRACT.md)（v1.4）
- 服务端：`app.py`（Flask + SQLite）+ `config.py` / `config.json`
- 客户端测试模块：`judge-client-tests/`（zght 提供，独立目录，不改服务端代码）

## 目录结构

```
YogduOJ-Judge/
├── app.py                   # 服务端：PUT / GET 接口、鉴权、校验、幂等、状态机、worker、503 出口
├── config.py                # 配置加载与校验（环境变量 > config.json > 内置默认值）
├── config.json              # 服务端配置
├── CONTRACT.md              # 接口契约 v1.4
├── README.md                # 本文件
├── tests/                   # 服务端 unittest 测试（49 项）
│   ├── support.py
│   ├── test_auth_and_input.py
│   ├── test_idempotency.py
│   ├── test_worker_and_recovery.py
│   ├── test_service_unavailable.py
│   └── test_config.py
├── judge-client-tests/      # 客户端与验收模块（独立目录，见其 README.md）
└── .gitignore               # 忽略 judge.db、__pycache__ 等运行产物
```

## 快速开始

```bash
python -m pip install flask
python app.py
```

默认监听 `0.0.0.0:5001`，启动时自动建表、把残留 `RUNNING` 刷回 `QUEUED`、起假 worker。

| 接口 | 说明 |
|---|---|
| `PUT /judge_api/jobs/<job_id>` | 发单：首次 `202`；同 ID 同内容 `200`；同 ID 不同内容 `409` |
| `GET /judge_api/jobs/<job_id>` | 查单：`200` 返回 `status` 与 `result`；无此单 `404` |

鉴权：`Authorization: Bearer dev-token`（默认令牌，可用 `JUDGE_TOKEN` 或 `config.json` 覆盖）。

跨机联调：同一局域网内访问 `http://<服务端本机 IP>:5001`，当前服务端地址 `http://10.31.25.3:5001`（IP 随网络变化，联调前先确认）。

## 配置

优先级：环境变量 > `config.json` > 内置默认值。配置文件路径可用 `JUDGE_CONFIG` 指定。

| JSON 配置项 | 默认值 | 环境变量覆盖 |
|---|---|---|
| `host` | `0.0.0.0` | `HOST` |
| `port` | `5001` | `PORT` |
| `database_path` | `judge.db` | `JUDGE_DB` |
| `service_token` | `dev-token` | `JUDGE_TOKEN` |
| `worker.work_seconds` | `1.0` | `JUDGE_WORKER_WORK_SECONDS` |
| `worker.idle_seconds` | `0.05` | `JUDGE_WORKER_IDLE_SECONDS` |

## 运行测试

**服务端（49 项，unittest）：**

```bash
python -m unittest discover -s tests -t . -v
```

**客户端与验收（在 `judge-client-tests/` 目录内执行）：**

```bash
cd judge-client-tests
python -m pip install -r requirements.txt
python acceptance.py --mode mock                     # 期望 PASS=21 FAIL=0 SKIP=0
python tests/test_client.py                          # 期望 Ran 30 tests OK
python acceptance.py --mode live --base-url http://127.0.0.1:5001 --poll-timeout 60
# 期望 PASS=18 FAIL=0 SKIP=2（503 注入两项默认跳过）
```

注意：`judge-client-tests/config.py` 是客户端配置，只在 `judge-client-tests/` 内运行，**不要**拷到根目录，也不要与本项目根目录的 `config.py` 混用。

## 本期边界

- 假 worker 固定返回 `AC`；真实编译 / 运行 / 比对尚未接入。
- 503 出口仅覆盖 SQLite 被锁 / 数据库不可用 / 内部异常兜底；联调用的临时 503 注入开关已移除。
- 未做的内容见 `CONTRACT.md` §9。
