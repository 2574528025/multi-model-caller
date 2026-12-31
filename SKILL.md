---
name: multi-model-caller
display_name: 多模调用
display_name_en: Multi-Model Caller
version: 2.2.0
author: "2574528025"
description: "「多模调用 / multi-model-caller」：在同一个 WorkBuddy 对话框内由主模型仅做调度指挥，拉起多个独立 AI 进程模块化并行干活以提高质量与效率。围绕 WorkBuddy 官方内置模型 hy4.1-flash、deepseek-v4.1-flash、glm-5.3-flash，内置文件级隔离、阶段串行、推理档位与上下文拉满、以及严格并发上限和防审核风控闸门。This skill should be used when the user wants multiple AI models or parallel subagent processes to build/implement a task modularly in one conversation with strict concurrency caps, or asks for a multi-AI construction squad."
description_zh: "主模型只调度，多个 AI 进程模块化并发施工；围绕官方三模型，推理与上下文拉满，内置并发上限与防风控闸门。"
description_en: "Commander-only orchestration with parallel AI worker processes building modular tasks, official three-model catalog, maxed reasoning/context, and strict rate-limit gates."
examples_zh:
  - "用多模调用做一个带 CLI 和测试的 Python 工具"
  - "多模调用：把这两个页面的前后端拆开并行开发"
  - "用多模调用并行写这三个模块，写完帮我集成验收"
examples_en:
  - "Use multi-model-caller to build a Python CLI tool with tests"
  - "multi-model-caller: develop frontend and backend in parallel"
  - "Use multi-model-caller to build these three modules in parallel and integrate them"
user-invocable: true
agent_created: true
---

# 多模调用（v2.2.0 · 主模型只指挥，多进程模块化施工）

## 定位与边界

本技能用于**建设/实现/生产**，不是审核。与「自动审查v2」分工明确：本技能负责把任务拆成独立模块、拉起多个 AI 进程并行干活、汇总与集成；「自动审查v2」负责事后三席盲审与放行门禁。

三个施工模型均指 WorkBuddy **官方内置限时免费模型**（不是本地 Loomy 网关的自定义模型）：

| 展示名 | 官方模型 ID | 最大上下文 | 最大输出 | 推理档位（智能度） | 适合承担 |
|---|---|---|---|---|---|
| Hy4.1 flash | `hy4.1-flash` | 960,000 | 64,000 | `high`（唯一档，不可关） | 前端、产品文案、结构化整理、超长上下文梳理 |
| DeepSeek-V4.1-Flash | `deepseek-v4.1-flash` | 1,000,000 | 128,000 | `low/high/max` → 取 `max` | 核心逻辑、算法、架构、复杂排障 |
| GLM-5.3-Flash | `glm-5.3-flash` | 1,000,000 | 131,072 | `low/high/max` → 取 `max` | 测试、文档、交叉验证、视觉理解 |

## 主对话模型选择（开工前必做）

1. 用 Bash 查 `echo $CODEBUDDY_CURRENT_MODEL_ID`。
2. **主调度推荐 `deepseek-v4.1-flash`**：三者中输入上下文 1,000,000（并列最高）、输出 128,000、推理档位支持 `max`（高于 `hy4.1-flash` 锁定的 `high`），复杂拆解与验收能力最强。备选 `glm-5.3-flash`（同为 1M 上下文、`max` 档、131,072 输出）。
3. 若当前会话不是推荐模型，如实告知用户并建议其在模型下拉框切换；**不要冒充模型，也不要自行切换会话模型**。
4. 主模型职责严格限定：需求拆解 → 模块划分 → 派单 → 验收 → 集成 → 交付。**不亲自写业务代码，不高频直连 API 刷量**。

## 能力拉满纪律（用户要求：子模型智能度与上下文拉到最大）

- 推理档位：DeepSeek / GLM 用 `max`，Hy4.1 用 `high`（官方最高档）。
- 上下文窗口：请求各模型 `supportedLengths` 最大值（1,000,000 / 1,000,000 / 960,000）；**输入不静默裁剪**，超出时拆小模块或显式说明，绝不偷偷截断。
- 输出预算：`max_tokens` 取官方 `maxOutputTokens`（64,000 / 128,000 / 131,072）；单个模块任务可按需在任务级调小以避免长输出拖慢，但默认值是拉满的。
- 温度：不覆盖服务端默认温度，避免干扰推理模型；需要确定性时在任务级单独指定。
- 每个子代理 prompt 开头显式写明：「使用最高推理档位与最大上下文窗口，输入材料完整纳入，不得裁剪或省略」。

## 并发上限与防审核风控（核心红线）

官方内置模型走 WorkBuddy 客户端登录态，**任何绕过客户端、解密凭证、高频直连官方网关的做法都可能触发审核风控，一律禁止**。安全并发口径：

1. **全局并发上限 9**（加主 AI 共 10 个 AI 进程；硬上限 12）。同批超过 9 个模块必须分批，不得一次拉起几十个子代理。
2. **单模型并发上限 3**（引擎 B）：同一模型同一时刻最多 3 个在途任务，三模型合计 9。同模型在途已满时新任务自动排队等待，不允许超发。
3. **阶段串行**：阶段 1 全部完成后才进入阶段 2；同阶段内才并发。文件写入范围（write_scope）在同阶段内必须零重叠，由 `build_plan.py` 强制校验。
4. **节奏控制**：派发间隔 ≥0.8s 并带 ±30% 抖动，60 秒滑窗 ≤45 次派发；遇到 429 指数退避（3s 起）并自动降一档并发，连续 3 次 429 触发 60s 熔断。
5. **单任务硬预算**：空闲超时 240s、单任务硬墙钟 900s（含重试）；失败补跑最多 2 轮，绝不无限重试刷接口。
6. **账号/鉴权 503 快速失败**：不重试、不刷量，如实告知用户恢复后再用 `--resume` 续跑。

## 引擎 A（默认 · 零风控 · 同一对话框原生并发）

无需任何 API Key，使用 WorkBuddy 原生 `Agent` 工具在同一对话框内并发拉起多个独立上下文施工进程：

1. **拆解**：主模型把需求拆成 N 个文件级隔离的模块，写 `<run>/spec.json`（格式运行 `python <SKILL_DIR>/scripts/build_plan.py --example` 查看）。
2. **生成并发安全计划**：
   ```bash
   python <SKILL_DIR>/scripts/build_plan.py --spec <run>/spec.json --out-dir <run>/plan
   ```
   校验 id 唯一、同阶段 write_scope 零重叠；按三模型轮转或 `prefer` 指派；某模型单阶段超额会自动顺延到下一阶段。输出 `<run>/plan/tasks.json`、`plan-report.md` 与每个模块的 `Mxx.prompt.md`。
3. **并发派单**：读取 `plan-report.md` 的阶段表。**每一阶段内，在一条消息里同时发出最多 9 个 `Agent` 调用**（`subagent_type="general-purpose"`），每个子代理的 prompt 取对应 `Mxx.prompt.md` 全文，并加上「最高推理档位、最大上下文、不得越界写入」的前置要求；不得在同一条消息里超过 9 个并发 Agent。
   - 子代理在自己的独立上下文里施工，只写自己 `write_scope` 内的文件，直接落盘到工作区。
   - 每阶段等该批全部返回后，主模型核对产物与验收标准，再进入下一阶段。
4. **汇总验收**：主模型检查所有模块产物、跑语法/测试/构建验证、处理跨模块接口对齐，写 `<run>/integration-log.md`。
5. **如实披露**：某模块失败、越界、未验证或上下文不足时明确列出，绝不把部分结果包装成完整交付。

## 引擎 B（可选 · 精确按三个官方模型 ID 并发）

当且仅当用户自行配置了官方模型的 OpenAI 兼容端点时使用（技能不内置、不解密 WorkBuddy 客户端凭证）：

1. 用户把端点与 Key 写到 `~/.workbuddy/multi-model-caller/endpoints.json`（或环境变量 `TRI_AI_SQUAD_BASE_URL` / `TRI_AI_SQUAD_API_KEY`，也可按席位 `TRI_AI_<SEAT>_BASE_URL` / `TRI_AI_<SEAT>_API_KEY` 单独指定）：
   ```json
   {
     "base_url": "https://<用户配置的兼容端点>/v1/chat/completions",
     "api_key": "<用户自行填写>",
     "seats": {
       "hy4.1-flash": {"model": "hy4.1-flash"},
       "deepseek-v4.1-flash": {"model": "deepseek-v4.1-flash"},
       "glm-5.3-flash": {"model": "glm-5.3-flash"}
     }
   }
   ```
   **绝不把 Key 写进技能目录或仓库。**
2. 预检：
   ```bash
   python <SKILL_DIR>/scripts/dispatch.py --list
   ```
   检查三席能力上限、推理档位、风控闸门参数与端点配置状态。
3. 执行引擎 A 第 1～2 步生成 `tasks.json`，再后台并发派发：
   ```bash
   python <SKILL_DIR>/scripts/dispatch.py --tasks-json <run>/plan/tasks.json --out-dir <run>/api --resume
   ```
   - 脚本自动在请求中带上 `reasoning_effort`（最高档）、`context_window`（最大长度）、`max_tokens`（官方上限），并强制执行 RateGate（全局并发 9、单模型 3、间隔抖动、滑窗限速、429 退避与熔断、双超时、截断判失败、防静默回退）。
   - 每完成一单立即原子落盘 `summary.json` 与 `<task>.md`；中断或失败后重跑同一条带 `--resume` 的命令只补未完成项，最多补 2 轮。
4. 主模型按引擎 A 第 4～5 步汇总验收并如实披露。

## 目录与约定

- `<SKILL_DIR>` = `C:/Users/25745/.workbuddy/skills/multi-model-caller`
- `python` 指当前可用 Python 3 解释器（≥3.10）；`build_plan.py` 与 `dispatch.py` 仅用标准库，无需 pip。
- 全部运行产物写到当前工作区的 `<run>` 目录（如 `<workspace>/squad-runs/<时间戳>/`），**不要写进技能目录**。
- 详细风控参数与排障见 `references/concurrency-policy.md`。

## 硬规则速查

1. 主模型只指挥不施工；子模型并发上限 9（加主 AI 共 10 进程）、单模型 3、阶段串行、write_scope 零重叠。
2. 子模型智能度与上下文拉满，输入不静默裁剪，输出截断不算成功。
3. 不解密或直连 WorkBuddy 官方内部网关；不在技能目录存任何凭证。
4. 429/503 按闸门退避或快失败，补跑最多 2 轮；失败、缺件、未验证如实披露。
