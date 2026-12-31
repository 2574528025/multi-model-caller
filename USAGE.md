# 使用说明（USAGE）

## 一、安装

**方式 1 · 技能市场**：WorkBuddy 左侧菜单【专家·技能·连接器】→【技能】→ 搜索「多模调用」→ 点右上角 + 安装。

**方式 2 · 手动安装**：把 `multi-model-caller/` 整个目录放进 `C:\Users\<你>\.workbuddy\skills\`，重启会话即可被识别。

**前置条件**：Python ≥3.10（两个脚本仅用标准库，无需 pip）。

## 二、开工前：选好主对话模型

| 推荐 | 模型 ID | 理由 |
|---|---|---|
| 首选 | `deepseek-v4.1-flash` | 1M 上下文 + `max` 推理 + 128k 输出，拆解与验收能力最强 |
| 备选 | `glm-5.3-flash` | 同为 1M 上下文 + `max` 档 + 131,072 输出 |

用 Bash 查当前模型：`echo $CODEBUDDY_CURRENT_MODEL_ID`。若不是推荐模型，请在模型下拉框手动切换——技能不会冒充或擅自切换会话模型。

主模型职责严格限定：**需求拆解 → 模块划分 → 派单 → 验收 → 集成**，不亲自写业务代码。

## 三、引擎 A（默认 · 零配置）

直接在对话框说：**「用多模调用做 XXX」**。主模型会依次执行：

1. **拆解**：写 `<workspace>/squad-runs/<时间戳>/spec.json`，每个模块含 `id / title / goal / write_scope / read_scope / acceptance / stage`，可选 `prefer` 指定施工模型。跨模块接口契约写在 `global_constraints` 里。
2. **生成并发安全计划**：
   ```bash
   python <SKILL_DIR>/scripts/build_plan.py --spec <run>/spec.json --out-dir <run>/plan
   ```
   自动校验：模块 id 唯一、同阶段 `write_scope` 零重叠（冲突 exit 3 拒绝）、席位轮转与超额顺延。产出 `tasks.json`、`plan-report.md`、每个模块的 `Mxx.prompt.md`。
3. **并发派单**：每阶段在**一条消息里同时发出最多 9 个 `Agent` 调用**，子代理 prompt 取对应 `Mxx.prompt.md` 全文。阶段全部返回后验收再进下一阶段。
4. **汇总验收**：核对产物、跑测试/构建、处理跨模块接口对齐、写 `integration-log.md`。

spec.json 格式示例：`python <SKILL_DIR>/scripts/build_plan.py --example`

## 四、引擎 B（可选 · 精确按官方模型 ID 派发）

当你有官方模型的 OpenAI 兼容端点时启用（技能不内置任何凭证）：

1. 写端点配置到 `~/.workbuddy/multi-model-caller/endpoints.json`：
   ```json
   {
     "base_url": "https://<你的兼容端点>/v1/chat/completions",
     "api_key": "<你的Key>",
     "seats": {
       "hy4.1-flash": {"model": "hy4.1-flash"},
       "deepseek-v4.1-flash": {"model": "deepseek-v4.1-flash"},
       "glm-5.3-flash": {"model": "glm-5.3-flash"}
     }
   }
   ```
   也可用环境变量 `TRI_AI_SQUAD_BASE_URL` / `TRI_AI_SQUAD_API_KEY`（或按席位 `TRI_AI_<SEAT>_BASE_URL`）。**不要把 Key 写进技能目录。**
2. 预检：`python <SKILL_DIR>/scripts/dispatch.py --list`
3. 先按引擎 A 第 1~2 步生成 `tasks.json`，然后：
   ```bash
   python <SKILL_DIR>/scripts/dispatch.py --tasks-json <run>/plan/tasks.json --out-dir <run>/api --resume
   ```
4. 主模型按引擎 A 第 4 步做集成验收。

### 引擎 B 命令行参数

| 参数 | 说明 |
|---|---|
| `--tasks-json <path>` | build_plan 生成的任务清单（必填） |
| `--out-dir <path>` | 产物目录 |
| `--resume` | 断点续跑：哈希一致的任务直接复用，零重复请求 |
| `--max-concurrency N` | 覆盖全局并发（受硬上限 12 封顶） |
| `--per-model-concurrency N` | 覆盖单模型并发（默认 3，不建议超过 3） |
| `--max-tokens N` | 覆盖单任务输出预算 |
| `--prompt <text>` / `--prompt-file <path>` | 快速模式：单份材料多席位并行 |
| `--models a,b,c` | 快速模式指定席位 |
| `--list` | 预检：席位映射、能力上限、风控参数 |

每个请求自动携带：`reasoning_effort`（各模型最高档）、`context_window`（最大窗口）、`max_tokens`（官方上限），不传 `temperature`（沿用官方默认）。

## 五、风控闸门（默认值，可按账号配额收紧）

| 闸门 | 值 |
|---|---|
| 全局并发 | 9（加主 AI 共 10 进程；硬上限 12） |
| 单模型并发 | 3（同模型超额自动排队） |
| 派发间隔 | ≥0.8s ±30% 抖动 |
| 滑窗限速 | 60 秒 ≤45 次派发 |
| 429 | 指数退避 3~24s + 自动降并发一档；连续 3 次熔断 60s |
| 503 | 账号/鉴权不可用，快速失败不重试 |
| 超时 | 空闲 240s / 单任务硬墙钟 900s |
| 补跑 | 最多 2 轮，绝不无限重试 |

## 六、排障

- **频繁 429**：把 `--max-concurrency` 降到 6 观察，必要时停 1~2 分钟再 `--resume`；不要往上调。
- **503 账号不可用**：凭据过期，重新登录/更新端点后再 `--resume`。
- **输出截断**：把该模块 `write_scope` 拆小或拆成两个模块；不要硬塞超长输入。
- **写范围冲突**：`build_plan.py` 会 exit 3 并列出冲突对；把相关模块拆到不同阶段或调整 `write_scope`。
- **某模块写越界**：验收时核对文件清单，回滚越界部分并把它拆到独立阶段。

## 七、常见问题

**Q：为什么拆解由主模型做而不让脚本拆？**
脚本只保证「文件不打架、并发不超限」这类机械安全；模块粒度与依赖顺序是语义判断，取决于主模型质量——所以推荐用 1M 上下文 + max 推理的主对话模型。

**Q：引擎 A 的子代理是什么模型？**
子代理继承当前主会话模型；想让三个官方模型分别上场，可按阶段切换会话模型，或走引擎 B 精确指派。

**Q：会触发账号风控吗？**
本技能所有并发都在安全区间内并保留 429/503 防护；引擎 A 完全走客户端原生通道，风险最低。若你的账号配额较小，先按上表把闸门收紧再跑。
