#!/usr/bin/env python3
"""「多模调用 / multi-model-caller」官方三模防风控并发调度引擎（纯 Python 标准库，Windows/macOS/Linux 通用）。

设计目标：主对话模型（推荐 deepseek-v4.1-flash）只做调度指挥，三个 WorkBuddy 官方限时免费模型
（hy4.1-flash / deepseek-v4.1-flash / glm-5.3-flash）模块化并发施工；推理档位与上下文窗口按官方上限拉满，
同时把瞬时并发、单模型并发、请求速率、429/503 反应全部约束在安全区间，避免触发账号审核风控。

注意：官方内置模型由 WorkBuddy 客户端登录态托管，本脚本不内置/解密任何客户端凭证。
默认推荐的零风控路径是引擎 A（主模型在同一对话框内并发拉起 Agent 子代理施工）；
本脚本是引擎 B，用于用户自行配置的 OpenAI 兼容官方模型端点（见 config.json 的 endpoint.user_config）。

核心防风控闸门（RateGate）：
  1. 全局并发上限（默认 9 = 加主 AI 共 10 进程，硬上限 12）
  2. 单模型并发上限（默认 3：同一模型最多 3 个在途，三模型合计 9）
  3. 派发最小间隔 + 随机抖动（默认 0.8s ±30%，避免机器式齐发）
  4. 60 秒滑动窗口速率上限（默认 45 req/min）
  5. 429 指数退避 + 自动降一档并发；连续 429 达阈值触发熔断冷却
  6. 503 账号不可用快速失败，不盲目重试（避免被判刷量）
  7. 双超时：HTTP 空闲超时 + 单任务硬墙钟预算（分块读取防慢滴字节挂死）
  8. 输出 token 预算封顶 + 截断判失败 + 防静默回退（返回模型不符即丢弃）
  9. 断点续跑与哈希复用，失败最多补跑 2 轮，绝不无限重试

用法示例：
  python dispatch.py --list
  python dispatch.py --tasks-json plan/tasks.json --out-dir runs/20270101 --resume
  python dispatch.py --prompt-file prompt.md --out-dir runs/quick --models hy4.1-flash,deepseek-v4.1-flash,glm-5.3-flash
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SKILL_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = SKILL_DIR / "config.json"
MASK = re.compile(r"(sk-[A-Za-z0-9_\-]{6,}|Bearer\s+[^\s\"']+)", re.I)
_HTTP_LOCAL = threading.local()
_LOCAL_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_CATALOG_CACHE: dict[str, tuple[float, dict | None]] = {}
_CATALOG_LOCK = threading.Lock()


def log(msg: str):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def mask(text: str, secret: str = "") -> str:
    s = str(text or "")
    if secret and len(secret) >= 6:
        s = s.replace(secret, "***")
    return MASK.sub("***", s)


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def atomic_write_json(path: Path, obj: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def safe_name(text: str) -> str:
    return re.sub(r"[^\w.\-]+", "_", str(text)).strip("_") or "task"


def env_key(seat: str, suffix: str) -> str:
    return "TRI_AI_" + re.sub(r"[^A-Za-z0-9]", "_", seat).upper() + "_" + suffix


def load_config(extra: str = "") -> dict:
    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if extra:
        ep = Path(extra).expanduser()
        layer = json.loads(ep.read_text(encoding="utf-8"))
        for k, v in layer.items():
            if k == "seats" and isinstance(v, list):
                by_name = {s["seat"]: s for s in cfg["seats"] if isinstance(s, dict) and s.get("seat")}
                for s in v:
                    if isinstance(s, dict) and s.get("seat"):
                        by_name[s["seat"]] = {**by_name.get(s["seat"], {}), **s}
                cfg["seats"] = list(by_name.values())
            else:
                cfg[k] = v
    return cfg


def load_user_endpoints(cfg: dict) -> dict:
    """读取用户自配的官方模型 OpenAI 兼容端点（不读取/解密 WorkBuddy 客户端登录凭证）。

    配置文件：~/.workbuddy/multi-model-caller/endpoints.json
    格式示例：
      {
        "base_url": "https://<your-endpoint>/v1/chat/completions",
        "api_key": "...",
        "seats": {
          "hy4.1-flash": {"base_url": "...", "api_key": "...", "model": "hy4.1-flash"},
          "deepseek-v4.1-flash": {"model": "deepseek-v4.1-flash"},
          "glm-5.3-flash": {"model": "glm-5.3-flash"}
        }
      }
    也可用环境变量 TRI_AI_SQUAD_BASE_URL / TRI_AI_SQUAD_API_KEY 及各席位 TRI_AI_<SEAT>_* 覆盖。
    """
    out: dict = {}
    rel = cfg.get("endpoint", {}).get("user_config", "")
    if rel:
        p = Path(rel).expanduser()
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    out = data
            except Exception as e:
                log(f"[警告] 端点配置解析失败（{p}）：{e}")
    return out


def _opener(url: str):
    host = (url or "").split("/")[2].split(":")[0] if "://" in (url or "") else ""
    if host in ("127.0.0.1", "localhost", "::1"):
        return lambda req, timeout: _LOCAL_OPENER.open(req, timeout=timeout)
    return urllib.request.urlopen


def http_get_json(url: str, headers: dict, timeout: float = 8.0):
    req = urllib.request.Request(url, headers=headers, method="GET")
    with _opener(url)(req, timeout=timeout) as resp:
        if resp.status != 200:
            return None
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def fetch_catalog(endpoint: str, key: str, ttl: float) -> dict | None:
    """拉取 GET /v1/models 白名单；失败返回 None（后续按 strict_catalog_check 决定是否放行）。"""
    base = endpoint[:-len("/chat/completions")] if endpoint.endswith("/chat/completions") else endpoint.rstrip("/")
    url = base.rstrip("/") + "/models"
    ck = f"{url}::{sha256_bytes(key.encode('utf-8'))[:8]}"
    now = time.time()
    with _CATALOG_LOCK:
        cached = _CATALOG_CACHE.get(ck)
        if cached and now - cached[0] < ttl:
            return cached[1]
    meta = None
    try:
        obj = http_get_json(url, {"Authorization": f"Bearer {key}"}, 8.0)
        if isinstance(obj, dict) and isinstance(obj.get("data"), list):
            meta = {m["id"]: m for m in obj["data"] if isinstance(m, dict) and m.get("id")}
    except Exception:
        meta = None
    with _CATALOG_LOCK:
        _CATALOG_CACHE[ck] = (now, meta)
    return meta


def normalize_endpoint(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if not u:
        return ""
    if u.endswith("/chat/completions"):
        return u
    path_part = re.sub(r"^https?://[^/]+", "", u)
    return u + "/chat/completions" if path_part else u + "/v1/chat/completions"


def resolve_seat(seat_cfg: dict, cfg: dict, user_endpoints: dict) -> dict:
    """解析官方模型席位：使用官方 model ID，端点与 Key 仅来自用户显式配置或环境变量。"""
    seat = seat_cfg["seat"]
    pre = env_key(seat, "")
    ep = cfg.get("endpoint", {})
    seat_override = (user_endpoints.get("seats", {}) or {}).get(seat, {}) or {}
    if not isinstance(seat_override, dict):
        seat_override = {}

    model = (os.environ.get(pre + "MODEL", "").strip()
             or seat_override.get("model", "")
             or seat_cfg.get("official_model_id", seat))
    base = (os.environ.get(pre + "BASE_URL", "").strip()
            or seat_override.get("base_url", "")
            or os.environ.get(ep.get("env_prefix", "TRI_AI_SQUAD_") + "BASE_URL", "").strip()
            or user_endpoints.get("base_url", ""))
    key = (os.environ.get(pre + "API_KEY", "").strip()
           or seat_override.get("api_key", "")
           or os.environ.get(ep.get("env_prefix", "TRI_AI_SQUAD_") + "API_KEY", "").strip()
           or user_endpoints.get("api_key", ""))
    if not key and seat_override.get("api_key_env"):
        key = os.environ.get(seat_override["api_key_env"], "").strip()
    if not key and user_endpoints.get("api_key_env"):
        key = os.environ.get(user_endpoints["api_key_env"], "").strip()

    reasoning = seat_cfg.get("reasoning", {})
    effort = os.environ.get(pre + "REASONING_EFFORT", "").strip() or reasoning.get("max_effort", "high")
    ctx_win = int(seat_cfg.get("context_window_max", seat_cfg.get("max_input_tokens", 1000000)))

    info = {
        "seat": seat, "display_name": seat_cfg.get("display_name", seat),
        "endpoint": normalize_endpoint(base), "key": key, "model": model,
        "available": False, "reason": "", "catalog": None, "alias_note": "",
        "max_input_tokens": seat_cfg.get("max_input_tokens"),
        "max_output_tokens": seat_cfg.get("max_output_tokens"),
        "context_window": ctx_win,
        "reasoning_effort": effort,
        "accept_returned": list(seat_cfg.get("accept_returned", [])),
    }
    if not info["endpoint"] or not key:
        info["reason"] = (
            f"未配置官方模型的 OpenAI 兼容端点/Key（配置 {ep.get('user_config', '')} 或设 "
            f"{pre}BASE_URL / {pre}API_KEY）。官方内置模型由 WorkBuddy 客户端登录态托管，"
            "技能不内置客户端凭证；请优先使用引擎 A（主模型在同一对话框内并发拉起 Agent 子代理施工），"
            "无需任何 API Key 且零额外风控"
        )
        return info

    strict = bool(ep.get("strict_catalog_check", False) or user_endpoints.get("strict_catalog_check", False))
    ttl = float(ep.get("catalog_cache_ttl_sec", 120))
    catalog = fetch_catalog(info["endpoint"], key, ttl)
    info["catalog"] = catalog
    if strict:
        if catalog is None:
            info["reason"] = "无法获取 /v1/models 白名单，按严格目录校验拒绝发送（防静默回退）"
            return info
        if model not in catalog:
            info["reason"] = (f"模型 {model} 不在 /v1/models 清单中；实际清单："
                              + ", ".join(sorted(catalog)[:20]) + "。已拒绝发送")
            return info
    info["available"] = True
    return info


class RateGate:
    """全局 + 单模型双层并发闸门，含启动抖动、滑动窗口限流、429 自适应降速与熔断。"""

    def __init__(self, rl: dict):
        self.limit = max(1, min(int(rl.get("max_concurrency", 3)), int(rl.get("hard_concurrency_cap", 6))))
        self.per_model = max(1, int(rl.get("per_model_concurrency", 1)))
        self.min_interval = max(0.0, float(rl.get("min_dispatch_interval_sec", 1.5)))
        self.jitter = max(0.0, min(0.8, float(rl.get("dispatch_jitter_ratio", 0.3))))
        self.rpm = max(1, int(rl.get("max_requests_per_minute", 20)))
        self.degrade_on_429 = bool(rl.get("degrade_on_429", True))
        self.circuit_count = max(1, int(rl.get("circuit_breaker_429_count", 3)))
        self.cooldown = max(0.0, float(rl.get("circuit_breaker_cooldown_sec", 60)))
        self.cv = threading.Condition()
        self.active = 0
        self.active_by_model: dict[str, int] = defaultdict(int)
        self.window: list[float] = []
        self.last_dispatch = 0.0
        self.open_until = 0.0
        self.consecutive_429 = 0
        self.degraded = False

    def _throttle_wait(self, now: float) -> float:
        waits = []
        # 滑动窗口：60 秒内最多 rpm 个派发
        self.window = [t for t in self.window if now - t < 60.0]
        if len(self.window) >= self.rpm:
            waits.append(max(0.0, 60.0 - (now - self.window[0]) + 0.05))
        # 最小间隔 + 随机抖动
        if self.last_dispatch > 0 and self.min_interval > 0:
            gap = self.min_interval * random.uniform(1.0 - self.jitter, 1.0 + self.jitter)
            waits.append(max(0.0, self.last_dispatch + gap - now))
        return max(waits, default=0.0)

    def acquire(self, seat: str, deadline: float) -> float | None:
        """在 deadline 前拿到派发许可；返回实际等待秒数，超时返回 None。"""
        while True:
            with self.cv:
                now = time.time()
                if now >= deadline:
                    return None
                cool = max(0.0, self.open_until - now)
                can_go = (cool <= 0 and self.active < self.limit
                          and self.active_by_model[seat] < self.per_model)
                if can_go:
                    wait = self._throttle_wait(now)
                    if wait > 0:
                        self.cv.wait(timeout=min(wait, max(0.05, deadline - now)))
                        continue
                    self.active += 1
                    self.active_by_model[seat] += 1
                    self.window.append(time.time())
                    self.last_dispatch = time.time()
                    return wait
                sleep_for = min(max(0.05, cool if cool > 0 else 0.5), max(0.05, deadline - now))
                self.cv.wait(timeout=sleep_for)

    def release(self, seat: str):
        with self.cv:
            self.active = max(0, self.active - 1)
            self.active_by_model[seat] = max(0, self.active_by_model[seat] - 1)
            self.cv.notify_all()

    def note_success(self):
        with self.cv:
            self.consecutive_429 = 0

    def note_429(self):
        with self.cv:
            self.consecutive_429 += 1
            if self.consecutive_429 >= self.circuit_count:
                self.open_until = time.time() + self.cooldown
                self.consecutive_429 = 0
                if self.degrade_on_429 and not self.degraded and self.limit > 1:
                    self.limit -= 1
                    self.degraded = True
                log(f"[风控熔断] 连续 429 达阈值：暂停派发 {self.cooldown:.0f}s，"
                    f"全局并发降为 {self.limit}，单模型并发 {self.per_model}")
                self.cv.notify_all()
            else:
                log(f"[限流] 收到 429（{self.consecutive_429}/{self.circuit_count}），执行退避")

    def stats(self) -> dict:
        with self.cv:
            return {"effective_concurrency": self.limit, "per_model_concurrency": self.per_model,
                    "active": self.active, "degraded": self.degraded,
                    "circuit_open": time.time() < self.open_until}


def _tune_sock_timeout(resp, seconds: float):
    if seconds <= 0:
        return
    for path in (("fp", "raw", "_sock"), ("fp", "_sock"), ("fp", "fp", "raw", "_sock")):
        try:
            obj = resp
            for attr in path:
                obj = getattr(obj, attr)
            obj.settimeout(seconds)
            return
        except Exception:
            continue


def _read_body_with_deadline(resp, idle_timeout: float, deadline: float | None, max_bytes: int = 64 * 1024 * 1024) -> str:
    chunks, total = [], 0
    read1 = getattr(resp, "read1", None)
    while True:
        now = time.time()
        if deadline is not None and now >= deadline:
            raise TimeoutError("响应传输超过任务硬截止预算")
        rem = idle_timeout if deadline is None else max(1.0, min(idle_timeout, deadline - now))
        _tune_sock_timeout(resp, rem)
        buf = read1(65536) if callable(read1) else resp.read(65536)
        if not buf:
            break
        chunks.append(buf)
        total += len(buf)
        if total > max_bytes:
            raise ValueError(f"响应体超过 {max_bytes // (1024 * 1024)}MB 上限")
    return b"".join(chunks).decode("utf-8", errors="replace")


def http_post_json(url: str, payload: dict, headers: dict, timeout: float):
    deadline = getattr(_HTTP_LOCAL, "deadline", None)
    rem = timeout if deadline is None else max(1.0, min(float(timeout), deadline - time.time()))
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with _opener(url)(req, timeout=rem) as resp:
            raw = _read_body_with_deadline(resp, float(timeout), deadline)
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = None
            return resp.status, parsed, raw
    except urllib.error.HTTPError as e:
        try:
            raw = _read_body_with_deadline(e, min(float(timeout), 30.0), deadline)
        except Exception:
            raw = ""
        finally:
            e.close()
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        return e.code, parsed, raw


def model_family(m: str) -> str:
    parts = re.split(r"[^a-z0-9]+", (m or "").lower())
    return parts[0] if parts and parts[0] else ""


def effective_max_tokens(seat_cfg: dict, info: dict, cfg: dict, override=None) -> int:
    raw = override if override is not None else seat_cfg.get("max_tokens", cfg.get("max_tokens", 16384))
    if isinstance(raw, str) and raw.lower() == "max":
        cap = int(info.get("max_output_tokens") or cfg.get("max_tokens_cap", 32768))
        return min(cap, int(cfg.get("max_tokens_cap", 32768)))
    return min(int(raw), int(cfg.get("max_tokens_cap", 32768)))


def call_model(seat_cfg: dict, info: dict, system_prompt: str, prompt: str,
               cfg: dict, gate: RateGate, overrides: dict | None = None) -> dict:
    ov = overrides or {}
    rl = cfg.get("rate_limit", {})
    started = time.time()
    res = {"seat": seat_cfg["seat"], "model": info["model"], "status": "error",
           "latency_ms": 0, "returned_model": "", "content": "", "error": "", "file": ""}
    mt = effective_max_tokens(seat_cfg, info, cfg, ov.get("max_tokens"))
    res["max_tokens"] = mt
    res["est_input_tokens"] = int((len(prompt) + len(system_prompt)) * 0.85)
    if info.get("max_input_tokens") and res["est_input_tokens"] + mt > info["max_input_tokens"]:
        res["context_warning"] = (
            f"估算输入约 {res['est_input_tokens']} tokens + max_tokens={mt} 接近或超出上下文 "
            f"{info['max_input_tokens']}；不静默裁剪输入，请拆小模块或调低 --max-tokens"
        )

    idle_timeout = float(ov.get("timeout_sec") or seat_cfg.get("timeout_sec") or cfg.get("timeout_sec", 180))
    hard_deadline = float(ov.get("task_deadline_sec") or seat_cfg.get("task_deadline_sec")
                          or cfg.get("task_deadline_sec", 480))
    hard_deadline = max(1.0, hard_deadline)
    deadline = started + hard_deadline
    max_net_retries = int(ov.get("max_net_retries", rl.get("max_net_retries", 1)))
    max_total_attempts = int(ov.get("max_total_attempts", rl.get("max_total_attempts", 3)))
    backoff_base = float(rl.get("backoff_base_sec", 3.0))
    backoff_max = float(rl.get("backoff_max_sec", 24.0))
    res["task_deadline_sec"] = hard_deadline

    payload = {
        "model": info["model"],
        "messages": [{"role": "system", "content": system_prompt}, {"role": "user", "content": prompt}],
        "max_tokens": mt,
        "stream": False,
    }
    # 智能度与上下文拉满：按官方 supportedEfforts 最高档与 supportedLengths 最大值请求，不静默裁剪输入
    if cfg.get("max_capability_policy", {}).get("request_reasoning_effort_max", True) and info.get("reasoning_effort"):
        payload["reasoning_effort"] = info["reasoning_effort"]
    if cfg.get("max_capability_policy", {}).get("request_context_window", True) and info.get("context_window"):
        payload["context_window"] = info["context_window"]
    temp = seat_cfg.get("temperature", cfg.get("temperature", None))
    if temp is not None:
        payload["temperature"] = temp

    headers = {"Authorization": f"Bearer {info['key']}", "Content-Type": "application/json"}
    net_retries = 0
    param_fixes = 0
    dropped_temp = False
    swapped_mt = False

    while True:
        attempts = res.get("attempts", 0) + 1
        res["attempts"] = attempts
        now = time.time()
        if attempts > max_total_attempts or now + 3 > deadline:
            res["latency_ms"] = int((time.time() - started) * 1000)
            if now + 3 > deadline and res["status"] != "ok":
                res["error"] = f"超过任务硬截止预算 {int(hard_deadline)}s（最后原因：{res['error'] or '响应超时'}）"
            else:
                res["error"] = f"达到最大尝试次数 {max_total_attempts}（最后原因：{res['error']}）"
            return res

        waited = gate.acquire(seat_cfg["seat"], deadline)
        if waited is None:
            res["latency_ms"] = int((time.time() - started) * 1000)
            res["error"] = "等待风控并发闸门/熔断冷却超过任务硬截止预算"
            return res
        try:
            if time.time() + 3 > deadline:
                res["error"] = "排队后剩余时间不足，放弃本次尝试"
                continue
            _HTTP_LOCAL.deadline = deadline
            status, data, raw = http_post_json(info["endpoint"], payload, headers, idle_timeout)
            res["latency_ms"] = int((time.time() - started) * 1000)
            if time.time() > deadline:
                res["status"] = "error"
                res["error"] = f"响应返回时已超硬截止 {int(hard_deadline)}s，不予采用"
                return res

            if status != 200:
                res["error"] = f"HTTP {status}: {mask(raw[:400], info['key'])}"
                raw_low = (raw or "").lower()
                # 账号/session 不可用属于凭据问题，快速失败，绝不靠重试刷接口
                if status == 503 and rl.get("auth_503_fast_fail", True) and (
                    "session" in raw_low or "账号" in (raw or "") or "login" in raw_low
                ):
                    res["error"] = ("端点账号不可用（session 过期或需重新登录）；已快速失败，未重试。"
                                    "请重新登录/更新端点凭据后再用 --resume 续跑")
                    return res
                if status in (400, 422) and param_fixes < 2:
                    if "max_tokens" in raw_low and "max_completion_tokens" in raw_low and not swapped_mt:
                        payload["max_completion_tokens"] = payload.pop("max_tokens", mt)
                        swapped_mt = True
                        param_fixes += 1
                        res["param_adjustments"] = res.get("param_adjustments", []) + ["改用 max_completion_tokens"]
                        continue
                    if "temperature" in raw_low and "temperature" in payload and not dropped_temp:
                        payload.pop("temperature", None)
                        dropped_temp = True
                        param_fixes += 1
                        res["param_adjustments"] = res.get("param_adjustments", []) + ["去掉 temperature"]
                        continue
                    mt_key = "max_completion_tokens" if swapped_mt else "max_tokens"
                    cur_mt = int(payload.get(mt_key, mt))
                    if "token" in raw_low:
                        mnum = re.search(r"(?:maximum|max|limit|at most|up to|<=|不超过)[^\d]{0,25}(\d{3,6})", raw_low)
                        cand = int(mnum.group(1)) if mnum else 0
                        if not cand or cand >= cur_mt or cand < 1024:
                            cand = max(4096, cur_mt // 2)
                        if cand < cur_mt:
                            payload[mt_key] = cand
                            param_fixes += 1
                            res["max_tokens"] = cand
                            res["param_adjustments"] = res.get("param_adjustments", []) + [f"max_tokens 降为 {cand}"]
                            continue
                if status == 429:
                    gate.note_429()
                    if net_retries < max_net_retries and time.time() + 5 < deadline:
                        net_retries += 1
                        wait = min(backoff_max, backoff_base * (2 ** (net_retries - 1)) * random.uniform(0.8, 1.25))
                        wait = min(wait, max(0.5, deadline - time.time() - 3))
                        log(f"[退避] {seat_cfg['seat']} HTTP 429，{wait:.1f}s 后第 {net_retries}/{max_net_retries} 次补试")
                        time.sleep(wait)
                        continue
                    return res
                if status >= 500:
                    if net_retries < max_net_retries and time.time() + 5 < deadline:
                        net_retries += 1
                        wait = min(backoff_max, backoff_base * net_retries * random.uniform(0.8, 1.25))
                        wait = min(wait, max(0.5, deadline - time.time() - 3))
                        log(f"[退避] {seat_cfg['seat']} HTTP {status}，{wait:.1f}s 后补试")
                        time.sleep(wait)
                        continue
                return res

            if not isinstance(data, dict):
                res["error"] = f"接口返回非 JSON：{mask(raw[:200], info['key'])}"
                return res
            gate.note_success()
            ret = str(data.get("model") or "")
            res["returned_model"] = ret
            allowed = [info["model"]] + list(info.get("accept_returned", []))
            mismatch = ret and ret not in allowed and (
                seat_cfg.get("strict_model_match", True)
                or (model_family(ret) and model_family(info["model"]) and model_family(ret) != model_family(info["model"]))
            )
            if mismatch:
                res["status"] = "fallback"
                res["error"] = (f"请求 {info['model']} 但网关返回 {ret}，疑似静默替换模型，结果不予采用"
                                "（如有意别名映射，可在席位配置 accept_returned 加白名单）")
                return res
            choice = (data.get("choices") or [{}])[0]
            res["finish_reason"] = choice.get("finish_reason", "")
            usage = data.get("usage") or {}
            res["completion_tokens"] = usage.get("completion_tokens", 0)
            msg = choice.get("message") or {}
            content = msg.get("content", "")
            if isinstance(content, list):
                content = "\n".join(p.get("text", "") for p in content if isinstance(p, dict))
            if res["finish_reason"] == "length":
                res["status"] = "truncated"
                res["partial_content"] = content
                res["error"] = (f"输出被 max_tokens 截断（finish_reason=length，completion_tokens="
                                f"{res['completion_tokens']}）；半截文本另存 .partial.md，不写正式结果")
                return res
            if not content.strip():
                res["status"] = "error"
                hint = f"；completion_tokens={res['completion_tokens']}"
                if msg.get("reasoning_content"):
                    hint += "（有 reasoning_content 但正文为空，通常推理耗尽输出预算）"
                res["error"] = "返回正文为空" + hint
                return res
            res["content"] = content
            res["status"] = "ok"
            return res
        except Exception as e:  # noqa: BLE001
            res["latency_ms"] = int((time.time() - started) * 1000)
            res["error"] = mask(f"{type(e).__name__}: {e}", info["key"])[:300]
            if net_retries < max_net_retries and time.time() + 5 < deadline and attempts < max_total_attempts:
                net_retries += 1
                wait = min(backoff_max, backoff_base * net_retries * random.uniform(0.8, 1.25))
                wait = min(wait, max(0.5, deadline - time.time() - 3))
                log(f"[网络重试] {seat_cfg['seat']} {res['error'][:80]}，{wait:.1f}s 后补试")
                time.sleep(wait)
                continue
            return res
        finally:
            _HTTP_LOCAL.deadline = None
            gate.release(seat_cfg["seat"])


def store_result(res: dict, out_dir: Path) -> dict:
    """把 ok 结果正文落盘为 <label>.md，截断正文落盘为 .partial.md；已复用结果不覆写。"""
    raw_bytes = res.pop("_bytes", None)
    partial = res.pop("partial_content", None)
    if raw_bytes is None and res.get("status") == "ok" and "content" in res and res.get("content"):
        raw_bytes = str(res["content"]).encode("utf-8")
    if raw_bytes is not None and res.get("status") == "ok":
        p = out_dir / f"{safe_name(res['seat'])}.md"
        p.write_bytes(raw_bytes)
        res["file"] = str(p.resolve())
        res["file_sha256"] = sha256_bytes(raw_bytes)
    elif res.get("status") == "truncated" and partial is not None:
        pp = out_dir / f"{safe_name(res['seat'])}.partial.md"
        pp.write_text(partial, encoding="utf-8")
        res["partial_file"] = str(pp)
    res.pop("content", None)
    return res


def load_prev_ok(out_dir: Path) -> dict:
    sp = out_dir / "summary.json"
    if not sp.is_file():
        return {}
    try:
        data = json.loads(sp.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return {r["seat"]: r for r in data.get("seats", []) if r.get("status") == "ok" and r.get("file")}


def can_reuse(prev: dict, p_hash: str, s_hash: str) -> bool:
    fp = Path(prev.get("file", ""))
    return (prev.get("prompt_sha256") == p_hash and prev.get("system_prompt_sha256") == s_hash
            and fp.is_file() and prev.get("file_sha256")
            and sha256_bytes(fp.read_bytes()) == prev["file_sha256"])


def build_task_jobs(tasks: list, cfg: dict, seat_map: dict, gate: RateGate, resume: bool, prev: dict,
                    user_endpoints: dict | None = None) -> tuple[list, dict, list]:
    user_endpoints = user_endpoints if user_endpoints is not None else load_user_endpoints(cfg)
    jobs, immediate, labels = [], {}, []
    for t in tasks:
        tid = str(t.get("id") or "").strip()
        if not tid:
            raise ValueError("任务 id 不能为空")
        label = safe_name(tid)
        labels.append(label)
        prompt = t.get("prompt") or ""
        if t.get("prompt_file"):
            prompt = Path(t["prompt_file"]).read_text(encoding="utf-8")
        if not prompt.strip():
            raise ValueError(f"任务 {tid} prompt 为空")
        sys_p = t.get("system_prompt") or cfg.get("system_prompt", "")
        p_hash, s_hash = sha256_bytes(prompt.encode("utf-8")), sha256_bytes(sys_p.encode("utf-8"))
        if resume and label in prev and can_reuse(prev[label], p_hash, s_hash):
            immediate[label] = prev[label] | {"reused": True, "seat": label}
            continue
        sname = t.get("seat") or ""
        sc = dict(seat_map.get(sname, {"seat": sname}))
        info = dict(t.get("_resolved_info") or {})
        if not info:
            info = resolve_seat(sc, cfg, user_endpoints)
        if t.get("model"):
            info["model"] = t["model"]
        # 任务级覆盖：统一映射到 call_model 实际读取的字段
        if t.get("base_url"):
            info["endpoint"] = normalize_endpoint(t["base_url"])
        if t.get("api_key"):
            info["key"] = t["api_key"]
        if "accept_returned" in t:
            info["accept_returned"] = list(t["accept_returned"])
        if not info.get("available"):
            immediate[label] = {"seat": label, "model": info.get("model", ""), "status": "unavailable",
                                "error": info.get("reason", "席位不可用"), "latency_ms": 0,
                                "file": "", "prompt_sha256": p_hash, "system_prompt_sha256": s_hash}
            continue
        ov = {}
        for k in ("max_tokens", "timeout_sec", "task_deadline_sec"):
            if k in t:
                ov[k] = t[k]
        def _job(sc=sc, info=info, sys_p=sys_p, prompt=prompt, cfg=cfg, gate=gate, ov=ov,
                 p_hash=p_hash, s_hash=s_hash):
            r = call_model(sc, info, sys_p, prompt, cfg, gate, ov)
            r["prompt_sha256"] = p_hash
            r["system_prompt_sha256"] = s_hash
            return r

        jobs.append((label, _job,
                     f"seat={sname} model={info['model']} 输入约{len(prompt)}字符",
                     p_hash, s_hash))
    return jobs, immediate, labels


def main() -> int:
    ap = argparse.ArgumentParser(description="多模调用：防风控并发调度引擎")
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--tasks-json", help="模块化施工任务清单 JSON（由 build_plan.py 生成）")
    src.add_argument("--prompt-file", help="单份材料多席位并行（快速模式）")
    src.add_argument("--prompt", help="直接传入单份材料文本")
    src.add_argument("--list", action="store_true", help="只做预检：网关目录、三席位映射与风控参数")
    ap.add_argument("--out-dir", default="", help="产物目录（默认 runs/<时间戳>）")
    ap.add_argument("--models", default="", help="快速模式下逗号分隔席位名（默认全部三席）")
    ap.add_argument("--config-file", default="", help="追加配置 JSON（覆盖默认 config.json）")
    ap.add_argument("--resume", action="store_true", help="断点续跑：复用已完成且哈希一致的任务")
    ap.add_argument("--max-concurrency", type=int, default=0, help="覆盖全局并发上限（受硬上限封顶）")
    ap.add_argument("--per-model-concurrency", type=int, default=0, help="覆盖单模型并发上限（默认 3，不建议超过 3）")
    ap.add_argument("--max-tokens", type=int, default=0, help="覆盖单任务输出 token 预算")
    ap.add_argument("--heartbeat-sec", type=float, default=None, help="心跳间隔秒（0 关闭）")
    ap.add_argument("--system-prompt", default="", help="覆盖默认 system_prompt")
    args = ap.parse_args()

    cfg = load_config(args.config_file)
    rl = cfg.setdefault("rate_limit", {})
    if args.max_concurrency > 0:
        rl["max_concurrency"] = args.max_concurrency
    if args.per_model_concurrency > 0:
        rl["per_model_concurrency"] = args.per_model_concurrency
    if args.max_tokens > 0:
        cfg["max_tokens"] = args.max_tokens
    if args.heartbeat_sec is not None:
        cfg["heartbeat_sec"] = args.heartbeat_sec
    if args.system_prompt:
        cfg["system_prompt"] = args.system_prompt
    gate = RateGate(rl)
    user_endpoints = load_user_endpoints(cfg)
    seat_cfgs = cfg.get("seats", [])
    seat_map = {s["seat"]: s for s in seat_cfgs}

    if args.list:
        print("主调度身份：会话主模型（仅指挥；推荐 " + cfg["dispatcher"]["recommended_model"] + "）")
        print("能力上限策略：推理档位=各模型最高档，上下文=各模型最大长度，输出=官方 maxOutputTokens，不裁剪输入")
        print("风控闸门：" + json.dumps({**gate.stats(), "rpm": gate.rpm,
                                      "min_interval_sec": gate.min_interval,
                                      "jitter_ratio": gate.jitter}, ensure_ascii=False))
        for sc in seat_cfgs:
            r = sc.get("reasoning", {})
            print(f"{sc['seat']} ({sc.get('display_name', '')}) | 官方ID={sc.get('official_model_id', '')} "
                  f"| 上下文={sc.get('context_window_max')} | 输出={sc.get('max_output_tokens')} "
                  f"| 推理档位={r.get('max_effort', 'high')}（支持 {','.join(r.get('supported_efforts', []))}）")
        rc = 0
        for sc in seat_cfgs:
            info = resolve_seat(sc, cfg, user_endpoints)
            if info["available"]:
                print(f"  [引擎B] {sc['seat']} -> {info['model']} | 端点已配置 | {info['endpoint']}")
            else:
                print(f"  [引擎B] {sc['seat']} -> 未配置端点（默认走引擎 A：原生 Agent 子代理并发）")
        return rc

    if not (args.tasks_json or args.prompt_file or args.prompt):
        ap.error("请提供 --tasks-json / --prompt-file / --prompt / --list 之一")

    out_dir = Path(args.out_dir) if args.out_dir else Path.cwd() / "runs" / time.strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.time()
    prev = load_prev_ok(out_dir) if args.resume else {}

    if args.tasks_json:
        spec = json.loads(Path(args.tasks_json).read_text(encoding="utf-8"))
        tasks = spec.get("tasks", [])
        if not tasks:
            print("错误：tasks.json 中 tasks 为空", file=sys.stderr)
            return 1
        # 解析本轮用到的席位，预检一次（目录缓存复用）
        for sc in seat_cfgs:
            sc["_resolved_info"] = resolve_seat(sc, cfg, user_endpoints)
        for t in tasks:
            sn = t.get("seat", "")
            if sn not in seat_map:
                print(f"错误：任务 {t.get('id')} 引用未知席位 {sn}", file=sys.stderr)
                return 1
            t["_resolved_info"] = seat_map[sn]["_resolved_info"]
        stages = sorted({int(t.get("stage", 1)) for t in tasks})
        log(f"任务模式：{len(tasks)} 个模块 / {len(stages)} 个阶段；并发={gate.limit}，单模型={gate.per_model}，"
            f"速率={gate.rpm}/min，间隔={gate.min_interval}s±{gate.jitter:.0%}")
        all_results = {}
        interrupted = False
        for stage in stages:
            group = [t for t in tasks if int(t.get("stage", 1)) == stage]
            log(f"=== 阶段 {stage}（{len(group)} 个模块，阶段内并发、阶段间串行）===")
            jobs, immediate, labels = build_task_jobs(group, cfg, seat_map, gate, args.resume, prev, user_endpoints)
            immediate = store_all(immediate, out_dir)
            all_results.update(immediate)
            # 用本阶段 job 函数闭包直接执行
            res, interrupted = _run_jobs_direct(jobs, immediate, out_dir, gate, cfg, started, labels)
            all_results.update(res)
            prev.update(res)
            # 每阶段结束后落盘累积 summary（含尚未执行阶段的既有完成记录），避免后续阶段续跑漏复用
            atomic_write_json(out_dir / "summary.json", {
                "mode": "multi-model-caller-tasks", "out_dir": str(out_dir),
                "duration_ms": int((time.time() - started) * 1000),
                "rate_limit": {**gate.stats(), "rpm": gate.rpm, "min_interval_sec": gate.min_interval},
                "stages": stages, "total": len(prev),
                "ok": sum(1 for r in prev.values() if r.get("status") == "ok"),
                "seats": sorted(prev.values(), key=lambda x: x["seat"]),
            })
            if interrupted:
                break
        summary = {"mode": "multi-model-caller-tasks", "out_dir": str(out_dir),
                   "duration_ms": int((time.time() - started) * 1000),
                   "rate_limit": {**gate.stats(), "rpm": gate.rpm, "min_interval_sec": gate.min_interval},
                   "stages": stages, "total": len(all_results),
                   "ok": sum(1 for r in all_results.values() if r.get("status") == "ok"),
                   "seats": sorted(all_results.values(), key=lambda x: x["seat"])}
        atomic_write_json(out_dir / "summary.json", summary)
        print(json.dumps(summary, ensure_ascii=False))
        if interrupted:
            return 130
        return 0 if summary["ok"] == summary["total"] else (2 if summary["ok"] else 1)

    # 快速模式：单 prompt 多席位并行
    prompt = args.prompt if args.prompt else Path(args.prompt_file).read_text(encoding="utf-8")
    if not prompt.strip():
        print("错误：材料为空", file=sys.stderr)
        return 1
    wanted = [s.strip() for s in args.models.split(",") if s.strip()] if args.models else [s["seat"] for s in seat_cfgs]
    tasks = [{"id": s, "seat": s, "prompt": prompt} for s in wanted]
    jobs, immediate, labels = build_task_jobs(tasks, cfg, seat_map, gate, args.resume, prev, user_endpoints)
    immediate = store_all(immediate, out_dir)
    res, interrupted = _run_jobs_direct(jobs, immediate, out_dir, gate, cfg, started, labels)
    all_results = {**immediate, **res}
    summary = {"mode": "multi-model-caller-seats", "out_dir": str(out_dir),
               "duration_ms": int((time.time() - started) * 1000),
               "rate_limit": {**gate.stats(), "rpm": gate.rpm, "min_interval_sec": gate.min_interval},
               "total": len(all_results), "ok": sum(1 for r in all_results.values() if r.get("status") == "ok"),
               "warnings": [f"{r['seat']}: {r['context_warning']}" for r in all_results.values() if r.get("context_warning")],
               "seats": [all_results[s] for s in labels if s in all_results]}
    atomic_write_json(out_dir / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False))
    return 130 if interrupted else (0 if summary["ok"] == summary["total"] else (2 if summary["ok"] else 1))


def store_all(d: dict, out_dir: Path) -> dict:
    return {k: store_result(dict(v), out_dir) for k, v in d.items()}


def _run_jobs_direct(jobs, immediate, out_dir, gate, cfg, started, order_labels):
    """jobs 内的函数已封装 call_model；按 stage 内并发执行并实时落盘。"""
    offset = len(immediate)
    total_this = len(jobs) + len(immediate)
    eff_workers = max(1, min(gate.limit, max(1, len(jobs))))
    results_by_label = dict(immediate)

    def build_summary(results):
        ordered = sorted(results, key=lambda x: order_labels.index(x["seat"]) if x["seat"] in order_labels else 999)
        ok = [r for r in ordered if r.get("status") == "ok"]
        return {"mode": "multi-model-caller-stage", "out_dir": str(out_dir),
                "duration_ms": int((time.time() - started) * 1000),
                "rate_limit": {**gate.stats(), "rpm": gate.rpm, "min_interval_sec": gate.min_interval},
                "total": total_this, "ok": len(ok),
                "warnings": [f"{r['seat']}: {r['context_warning']}" for r in ordered if r.get("context_warning")],
                "seats": ordered}

    atomic_write_json(out_dir / "summary.json", build_summary(list(results_by_label.values())))
    interrupted = False
    if jobs:
        pool = cf.ThreadPoolExecutor(max_workers=eff_workers)
        futs = {}
        try:
            for label, fn, note, _ph, _sh in jobs:
                futs[pool.submit(fn)] = (label, time.time(), note)
            pending = set(futs.keys())
            done = len(immediate)
            hb = float(cfg.get("heartbeat_sec", 15))
            while pending:
                finished, pending = cf.wait(pending, timeout=hb if hb > 0 else None, return_when=cf.FIRST_COMPLETED)
                if not finished and pending:
                    log(f"[心跳] 已完成 {done}/{total_this}，本阶段并发={gate.stats()['active']}/{gate.limit}，"
                        f"排队={len(pending)}")
                    continue
                for fut in finished:
                    label, st, note = futs[fut]
                    try:
                        r = fut.result()
                    except Exception as e:  # noqa: BLE001
                        r = {"seat": label, "status": "error", "error": f"调度异常: {type(e).__name__}: {e}"}
                    r["seat"] = label
                    r = store_result(r, out_dir)
                    results_by_label[label] = r
                    done += 1
                    lat = (r.get("latency_ms") or int((time.time() - st) * 1000)) / 1000.0
                    if r.get("status") == "ok":
                        log(f"[完成 {done}/{total_this}] {label} {'复用' if r.get('reused') else 'OK'} {lat:.1f}s {note}")
                    else:
                        log(f"[未完成 {done}/{total_this}] {label} status={r.get('status')} "
                            f"原因={mask(r.get('error', ''), '')[:160]}")
                    atomic_write_json(out_dir / "summary.json", build_summary(list(results_by_label.values())))
        except KeyboardInterrupt:
            interrupted = True
            for f in futs:
                f.cancel()
            pool.shutdown(wait=False, cancel_futures=True)
            log("[中断] 已完成结果已实时落盘，加 --resume 续跑")
        finally:
            if not interrupted:
                pool.shutdown(wait=True)
    return results_by_label, interrupted


if __name__ == "__main__":
    sys.exit(main())
