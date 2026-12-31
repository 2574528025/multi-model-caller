#!/usr/bin/env python3
"""「多模调用」模块化任务拆解与并发安全校验器（纯 Python 标准库）。

主模型只负责写模块规格 spec.json，本脚本负责：
  1. 校验模块 id 唯一、同阶段文件写入范围（write_scope）零重叠，杜绝并发写冲突
  2. 按官方三模型轮转或 prefer 指派席位，并保证同一模型在单阶段内并发不超过 per_model_concurrency
  3. 生成每个模块的完整施工 prompt（独占写范围、全局约束、验收标准、交付格式）
  4. 输出 dispatch.py 可直接执行的 tasks.json 与并发安全报告 plan-report.md

用法：
  python build_plan.py --spec spec.json --out-dir runs/20270101/plan
  python build_plan.py --example
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SKILL_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = SKILL_DIR / "config.json"

EXAMPLE = {
    "project": "示例项目",
    "brief": "一句话说明本次施工目标与产品背景",
    "global_constraints": [
        "不修改 write_scope 之外的任何文件",
        "沿用项目现有依赖与编码风格，不新增第三方依赖",
        "每个模块需自带最小可验证的自测结论"
    ],
    "seats": ["hy4.1-flash", "deepseek-v4.1-flash", "glm-5.3-flash"],
    "per_model_concurrency": 1,
    "modules": [
        {
            "id": "M01",
            "title": "核心数据层",
            "goal": "实现数据模型与持久化接口",
            "write_scope": ["src/models.py", "src/store.py"],
            "read_scope": ["README.md"],
            "acceptance": "可通过单元测试验证增删改查与异常分支",
            "stage": 1,
            "prefer": "deepseek-v4.1-flash"
        },
        {
            "id": "M02",
            "title": "接口层",
            "goal": "实现 REST 路由与参数校验",
            "write_scope": ["src/api.py"],
            "read_scope": ["src/models.py"],
            "acceptance": "路由与入参校验完整，错误码统一",
            "stage": 1
        },
        {
            "id": "M03",
            "title": "文档与测试",
            "goal": "补齐使用文档与集成测试",
            "write_scope": ["docs/", "tests/"],
            "read_scope": ["src/"],
            "acceptance": "文档可执行，集成测试通过",
            "stage": 2
        }
    ]
}

PROMPT_TEMPLATE = """你是「多模调用」中的独立施工模块负责人。只完成本模块任务，不越界修改其他模块负责的文件。

## 项目背景
{project}：{brief}

## 全局约束（必须遵守）
{constraints}

## 本模块信息
- 模块编号：{mid}
- 标题：{title}
- 目标：{goal}
- 独占写入范围（只允许创建/修改这些文件或目录）：{write_scope}
- 允许读取参考范围：{read_scope}
- 验收标准：{acceptance}

## 施工要求
1. 严格只在「独占写入范围」内写文件；如需改动范围外文件，在交付说明里提出建议，不要直接动手。
2. 若独占写入范围是目录，只在该目录内创建新文件，不改动目录外同名文件。
3. 输出可直接落地的完整代码/内容，不要只给思路或伪代码；关键接口与数据结构要与全局约束一致。
4. 考虑边界条件、异常处理与可测试性；代码需符合项目现有风格。
5. 不要重复实现其他模块的职责，也不要替别的模块写文件。

## 交付格式
## 模块 {mid} 交付
### 修改/新建文件清单
- <路径>（一句话说明）
### 关键实现
- <核心逻辑说明与完整代码块>
### 自测与验收核对
- 逐条对照验收标准写验证结论（未验证的如实写「未验证」）
### 需要主调度协调的事项
- 无 / 具体列出跨模块依赖或范围外改动建议
"""


def norm_path(p: str) -> str:
    s = str(p).replace("\\", "/").strip().rstrip("/")
    s = re.sub(r"^\./", "", s)
    return s.lower()


def paths_overlap(a: str, b: str) -> bool:
    """目录与文件、目录与目录的前缀重叠检查。"""
    a, b = norm_path(a), norm_path(b)
    if a == b:
        return True
    # 目录前缀：a 是 b 的父目录，或 b 是 a 的父目录
    if a.endswith("/") or "/" in a:
        if b.startswith(a.rstrip("/") + "/"):
            return True
    if b.endswith("/") or "/" in b:
        if a.startswith(b.rstrip("/") + "/"):
            return True
    return False


def build_prompt(mod: dict, spec: dict) -> str:
    constraints = spec.get("global_constraints", []) or ["不做范围外修改"]
    cons_lines = "\n".join(f"{i}. {c}" for i, c in enumerate(constraints, 1))
    ws = mod.get("write_scope") or []
    rs = mod.get("read_scope") or []
    return PROMPT_TEMPLATE.format(
        project=spec.get("project", "未命名项目"),
        brief=spec.get("brief", ""),
        constraints=cons_lines,
        mid=mod.get("id", ""),
        title=mod.get("title", ""),
        goal=mod.get("goal", ""),
        write_scope="、".join(f"`{x}`" for x in ws) if ws else "（未指定，须在主调度确认后补充）",
        read_scope="、".join(f"`{x}`" for x in rs) if rs else "（按需要读取）",
        acceptance=mod.get("acceptance", "代码可运行、无明显语法错误"),
    )


def main() -> int:
    ap = argparse.ArgumentParser(description="多模调用：模块计划生成与并发安全校验")
    ap.add_argument("--spec", help="模块规格 JSON 文件路径")
    ap.add_argument("--out-dir", help="输出目录（生成 tasks.json 与 plan-report.md）")
    ap.add_argument("--example", action="store_true", help="打印示例 spec.json 后退出")
    ap.add_argument("--per-model-concurrency", type=int, default=0, help="覆盖单模型并发上限（默认取 config.json 的 1）")
    args = ap.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if args.example:
        print(json.dumps(EXAMPLE, ensure_ascii=False, indent=2))
        return 0
    if not args.spec or not args.out_dir:
        ap.error("需要 --spec 与 --out-dir（或先用 --example 查看格式）")

    spec = json.loads(Path(args.spec).read_text(encoding="utf-8"))
    modules = spec.get("modules", [])
    if not modules:
        print("错误：spec.json 中 modules 为空", file=sys.stderr)
        return 1
    seats = [s for s in (spec.get("seats") or [x["seat"] for x in cfg["seats"]]) if s in {x["seat"] for x in cfg["seats"]}]
    if not seats:
        print("错误：无有效施工席位", file=sys.stderr)
        return 1
    per_model = max(1, int(args.per_model_concurrency or spec.get("per_model_concurrency")
                           or cfg["rate_limit"]["per_model_concurrency"]))

    # 1) 校验 id 唯一
    ids = [str(m.get("id", "")).strip() for m in modules]
    if any(not i for i in ids) or len(set(ids)) != len(ids):
        print("错误：模块 id 缺失或重复", file=sys.stderr)
        return 1

    # 2) 同阶段写范围冲突检查（若未指定 stage，先按 1 处理）
    stage_of = {m["id"]: int(m.get("stage", 1)) for m in modules}
    conflicts = []
    for i, a in enumerate(modules):
        for b in modules[i + 1:]:
            if stage_of[a["id"]] != stage_of[b["id"]]:
                continue
            for pa in a.get("write_scope", []):
                for pb in b.get("write_scope", []):
                    if paths_overlap(pa, pb):
                        conflicts.append(f"{a['id']}({pa}) 与 {b['id']}({pb}) 在阶段 {stage_of[a['id']]} 写范围重叠")
    if conflicts:
        print("错误：模块写范围冲突，必须拆到不同阶段或调整 write_scope：", file=sys.stderr)
        for c in conflicts:
            print("  - " + c, file=sys.stderr)
        return 3

    # 3) 分配席位：prefer 优先 + 轮转；单阶段单模型超额则顺延到下一阶段
    assigned = {}
    deferred = []
    cursor = 0
    for m in sorted(modules, key=lambda x: (stage_of[x["id"]], x["id"])):
        st = stage_of[m["id"]]
        prefer = m.get("prefer")
        candidates = ([prefer] if prefer in seats else []) + seats[cursor % len(seats):] + seats[:cursor % len(seats)]
        chosen = None
        for s in candidates:
            cnt = sum(1 for k, v in assigned.items() if v["seat"] == s and v["stage"] == st)
            if cnt < per_model:
                chosen = s
                cursor = (seats.index(s) + 1) % len(seats)
                break
        if chosen is None:
            st += 1
            deferred.append(f"{m['id']} 因阶段 {stage_of[m['id']]} 三席均已占满，顺延到阶段 {st}")
            chosen = seats[cursor % len(seats)]
            cursor = (seats.index(chosen) + 1) % len(seats)
        assigned[m["id"]] = {"seat": chosen, "stage": st}
        stage_of[m["id"]] = st

    # 顺延后重新检查写范围冲突（顺延可能改变了阶段）
    final_conflicts = []
    for i, a in enumerate(modules):
        for b in modules[i + 1:]:
            if stage_of[a["id"]] != stage_of[b["id"]]:
                continue
            for pa in a.get("write_scope", []):
                for pb in b.get("write_scope", []):
                    if paths_overlap(pa, pb):
                        final_conflicts.append(f"{a['id']}({pa}) 与 {b['id']}({pb}) 阶段 {stage_of[a['id']]}")
    if final_conflicts:
        print("错误：顺延后仍存在写范围冲突，请手动指定 stage：", file=sys.stderr)
        for c in final_conflicts:
            print("  - " + c, file=sys.stderr)
        return 3

    # 4) 生成 tasks.json 与报告
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    tasks = []
    for m in modules:
        info = assigned[m["id"]]
        prompt = build_prompt(m, spec)
        pf = out_dir / f"{m['id']}.prompt.md"
        pf.write_text(prompt, encoding="utf-8")
        tasks.append({
            "id": m["id"],
            "seat": info["seat"],
            "stage": info["stage"],
            "prompt_file": str(pf.resolve()),
            "write_scope": m.get("write_scope", []),
            "title": m.get("title", ""),
        })
    tasks_path = out_dir / "tasks.json"
    tasks_path.write_text(json.dumps({"tasks": tasks}, ensure_ascii=False, indent=2), encoding="utf-8")

    stages = sorted({t["stage"] for t in tasks})
    peak = max((sum(1 for t in tasks if t["stage"] == s) for s in stages), default=0)
    seat_count = Counter(t["seat"] for t in tasks)
    lines = [
        "# 多模调用计划（并发安全校验通过）", "",
        f"- 项目：{spec.get('project', '未命名项目')}",
        f"- 模块数：{len(tasks)}；阶段数：{len(stages)}；单阶段最大并发任务数：{peak}",
        f"- 单模型并发上限：{per_model}（阶段内每模型最多 {per_model} 个任务）",
        f"- 写范围冲突：0（已逐对校验文件/目录前缀重叠）",
        f"- 席位分配：{', '.join(f'{k}={v}' for k, v in seat_count.items())}", "",
        "## 阶段与席位分配", "",
        "| 阶段 | 模块 | 施工模型 | 独占写入范围 |",
        "|---|---|---|---|",
    ]
    by_id = {m["id"]: m for m in modules}
    for t in sorted(tasks, key=lambda x: (x["stage"], x["id"])):
        lines.append(f"| {t['stage']} | {t['id']} {t['title']} | {t['seat']} | "
                     + ", ".join(f"`{x}`" for x in by_id[t["id"]].get("write_scope", [])) + " |")
    if deferred:
        lines += ["", "## 自动顺延说明", ""] + [f"- {d}" for d in deferred]
    lines += ["", "## 执行", "",
              "```bash",
              f"python <skill>/scripts/dispatch.py --tasks-json {tasks_path} --out-dir <run-dir> --resume",
              "```", ""]
    report = out_dir / "plan-report.md"
    report.write_text("\n".join(lines), encoding="utf-8")
    print(json.dumps({"tasks_json": str(tasks_path.resolve()), "report": str(report.resolve()),
                      "modules": len(tasks), "stages": stages, "peak_parallel": peak,
                      "per_model_concurrency": per_model, "deferred": deferred}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
