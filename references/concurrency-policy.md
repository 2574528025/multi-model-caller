# 并发上限与防审核风控策略（multi-model-caller v2.1.0）

## 为什么要限流

WorkBuddy 官方内置模型（`hy4.1-flash` / `deepseek-v4.1-flash` / `glm-5.3-flash`）由客户端登录态托管，带每日赠送免费额度与账号级配额。短时间高并发、同账号重复请求、429 后继续猛冲，都容易触发限流甚至账号风控审核。因此本技能把"提高质量与效率"建立在**模块化分工 + 受控并发**上，而不是无脑堆并发。

## 参数表（config.json `rate_limit`）

| 参数 | 默认值 | 作用 |
|---|---|---|
| `max_concurrency` | 9 | 全局同时在途任务数上限（加主 AI 共 10 个 AI 进程） |
| `hard_concurrency_cap` | 12 | 即使命令行调大也被封顶的硬上限 |
| `per_model_concurrency` | 3 | 单个模型同时在途任务数；三模型合计 9 |
| `min_dispatch_interval_sec` | 0.8 | 两次派发最小间隔 |
| `dispatch_jitter_ratio` | 0.3 | 间隔 ±30% 随机抖动，打散机器式齐发特征 |
| `max_requests_per_minute` | 45 | 60 秒滑动窗口派发上限 |
| `backoff_base_sec` / `backoff_max_sec` | 3 / 24 | 429/5xx 指数退避区间（带抖动） |
| `max_net_retries` / `max_total_attempts` | 1 / 3 | 收敛重试，禁止无限补试 |
| `degrade_on_429` | true | 429 时自动把全局并发降一档 |
| `circuit_breaker_429_count` / `cooldown_sec` | 3 / 60 | 连续 3 次 429 熔断并冷却 60 秒 |
| `auth_503_fast_fail` | true | 账号/session 不可用时立即失败，绝不重试刷量 |
| `timeout_sec` / `task_deadline_sec` | 240 / 900 | 空闲超时与单任务硬墙钟预算（含重试） |
| `max_resume_rounds` | 2 | 断点续跑最多 2 轮 |

## 并发安全模型

- **阶段（stage）是并发边界**：同一 stage 内允许并发，跨 stage 必须串行。
- **write_scope 是文件边界**：同一 stage 任意两个模块的写范围（含目录前缀）不得重叠；`build_plan.py` 逐对校验，冲突直接退出码 3 拒绝生成。
- **席位轮转与顺延**：同 stage 内某模型分配数超过 `per_model_concurrency` 时，溢出模块自动顺延到下一 stage，保证任何时刻每模型最多 3 个在途请求。

## 引擎 A vs 引擎 B

| 维度 | 引擎 A（默认，原生 Agent 子代理） | 引擎 B（用户配置端点，dispatch.py） |
|---|---|---|
| 凭证 | 复用 WorkBuddy 当前会话登录态 | 用户自配 `endpoints.json` 或环境变量 |
| 模型指定 | 子代理继承当前主会话模型；按阶段切换会话模型可让三模型分别参与 | 精确到 `hy4.1-flash` / `deepseek-v4.1-flash` / `glm-5.3-flash` 逐个派发 |
| 风控风险 | 最低（完全在客户端原生通道内） | 取决于用户端点；已由 RateGate 严格限速 |
| 并发上限 | 单条消息最多 9 个 Agent 调用，阶段串行 | 全局 9、单模型 3、间隔抖动、滑窗 45/min |
| 断点续跑 | 由主模型按模块产物核对 | `--resume` 哈希复用，只补未完成 |

## 能力拉满的具体请求字段（引擎 B）

`dispatch.py` 按官方产品配置中的模型元数据构造请求：

| 模型 | `model` | `context_window` | `max_tokens` | `reasoning_effort` |
|---|---|---|---|---|
| Hy4.1 flash | `hy4.1-flash` | 960000 | 64000 | `high` |
| DeepSeek-V4.1-Flash | `deepseek-v4.1-flash` | 1000000 | 128000 | `max` |
| GLM-5.3-Flash | `glm-5.3-flash` | 1000000 | 131072 | `max` |

不清空/不裁剪输入，`temperature` 默认不传（沿用官方默认），`finish_reason == "length"` 判截断而非成功，返回 `model` 与请求不符判静默回退丢弃。

## 排障

- **收到 429**：不要手改并发往上调；按退避等待，或把 `--max-concurrency` 降到 6，必要时停 1～2 分钟再 `--resume`。
- **收到 503 且提示 session/账号不可用**：这是账号凭据过期，重试无效；恢复登录后再 `--resume`。
- **任务输出截断**：调小该模块 `write_scope` 或拆成两个模块；不要静默截断输入硬塞。
- **某模块写越界**：主模型验收时核对 `git diff` 或文件清单，回滚越界部分并把它拆到独立阶段。
- **想提高并发**：先确认账号配额与风控余量，`--max-concurrency` 最高 12，且 `per_model_concurrency` 不建议超过 3；若仍频繁 429，说明上限应下调而非上调。
