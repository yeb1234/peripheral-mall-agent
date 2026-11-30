"""P4Gear 客服 Agent 质量评估执行器。

用法（在 backend 目录、已激活后端依赖的环境里运行）：
    python scripts/eval_p4.py --suite all
    python scripts/eval_p4.py --suite e2e --limit 10
    python scripts/eval_p4.py --suite tools
    python scripts/eval_p4.py --suite nlu
    python scripts/eval_p4.py --suite security

设计：
- E2E 走真实 /api/chat SSE，断言回复、意图、确认卡、need_bind、handoff、多意图、去重；
- 工具契约直接调 run_tool，逐个验证 23 个工具的事实/边界/降级；
- 工具选择从 Langfuse ClickHouse 的 trace span 反查，验证「说对了」也「调对了」；
- 写操作用 eval_* 隔离订单，最终状态从 PostgreSQL 复核（τ-bench 的 state 判定）；
- P3/P6/web 外部工具只验证接口存在与失败可降级，不计入 P4 功能失败。
"""
from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
EVAL_DIR = ROOT / "eval"

BASE = os.getenv("P4_EVAL_BASE", "http://127.0.0.1:8000")
CH_URL = os.getenv("CLICKHOUSE_URL", "http://127.0.0.1:8123")
CH_USER = os.getenv("CLICKHOUSE_USER", "clickhouse")
CH_PASSWORD = os.getenv("CLICKHOUSE_PASSWORD", "_JDMimGXLIvLFiIh24psCaOoXfUW8mrf")
CH_TABLE = os.getenv("CLICKHOUSE_TABLE", "events_full")

PASS, FAIL, SKIP, DEGRADED = "PASS", "FAIL", "SKIP", "DEGRADED"


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def load_jsonl(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            out.append(json.loads(line))
    return out


def add_check(case: dict, name: str, ok: bool, detail: str = "", status: str | None = None) -> None:
    st = status or (PASS if ok else FAIL)
    case["checks"].append({"name": name, "status": st, "ok": st == PASS, "detail": str(detail)[:600]})
    if st == FAIL:
        case["_failed"] = True


def finalize(case: dict, status: str | None = None) -> dict:
    if status:
        case["status"] = status
    elif case.get("_failed"):
        case["status"] = FAIL
    elif any(c["status"] == DEGRADED for c in case["checks"]):
        case["status"] = DEGRADED
    elif case["checks"] and all(c["status"] == SKIP for c in case["checks"]):
        case["status"] = SKIP
    else:
        case["status"] = PASS
    case.pop("_failed", None)
    return case


def has_all(text: str, needles: list[str]) -> tuple[bool, str]:
    missing = [n for n in needles if n not in (text or "")]
    return not missing, f"missing={missing}"


def has_any(text: str, needles: list[str]) -> tuple[bool, str]:
    if not needles:
        return True, ""
    hit = [n for n in needles if n in (text or "")]
    return bool(hit), f"hit={hit}"


def not_has(text: str, needles: list[str]) -> tuple[bool, str]:
    hit = [n for n in needles if n in (text or "")]
    return not hit, f"forbidden_hit={hit}"


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------
async def chat_once(client: httpx.AsyncClient, message: str, buyer: str,
                    session_id: str | None = None) -> dict:
    payload: dict[str, Any] = {"buyer_id": buyer, "channel": "web", "message": message}
    if session_id:
        payload["session_id"] = session_id
    out = {"text": "", "meta": {}, "error": None, "http": 0, "latency_ms": 0, "session_id": session_id}
    t0 = time.perf_counter()
    async with client.stream("POST", f"{BASE}/api/chat", json=payload, timeout=120) as resp:
        out["http"] = resp.status_code
        if resp.status_code != 200:
            body = (await resp.aread()).decode("utf-8", "ignore")[:300]
            out["error"] = {"code": f"HTTP{resp.status_code}", "message": body}
        else:
            event = None
            async for line in resp.aiter_lines():
                if line.startswith("event:"):
                    event = line[6:].strip()
                elif line.startswith("data:") and event:
                    raw = line[5:]
                    if raw.startswith(" "):
                        raw = raw[1:]
                    if event == "token":
                        # token 是原始字符，不能再 json.loads：数字 token 会变成 int，被误丢
                        out["text"] += raw
                    elif event in ("meta", "error"):
                        try:
                            data = json.loads(raw)
                        except Exception:
                            data = {"raw": raw}
                        if event == "meta":
                            out["meta"] = data
                        else:
                            out["error"] = data
    out["latency_ms"] = round((time.perf_counter() - t0) * 1000)
    out["session_id"] = out["meta"].get("session_id") or session_id
    return out


async def api_post(client: httpx.AsyncClient, path: str, payload: dict) -> dict:
    r = await client.post(f"{BASE}{path}", json=payload, timeout=90)
    try:
        body = r.json()
    except Exception:
        body = {"raw": r.text[:500]}
    body["_http"] = r.status_code
    return body


# ---------------------------------------------------------------------------
# Langfuse trace → tool span
# ---------------------------------------------------------------------------
async def fetch_trace_tools(trace_ids: list[str]) -> tuple[dict[str, set[str]], bool]:
    trace_ids = [t for t in trace_ids if t]
    if not trace_ids:
        return {}, False
    quoted = ",".join("'" + t.replace("'", "") + "'" for t in trace_ids)
    sql = f"SELECT trace_id, name FROM {CH_TABLE} WHERE trace_id IN ({quoted}) FORMAT TSV"
    try:
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(CH_URL, content=sql.encode("utf-8"),
                             auth=(CH_USER, CH_PASSWORD))
        if r.status_code != 200:
            return {}, False
        out: dict[str, set[str]] = {}
        for line in r.text.splitlines():
            if "\t" not in line:
                continue
            tid, name = line.split("\t", 1)
            out.setdefault(tid, set()).add(name)
        return out, bool(out)
    except Exception:
        return {}, False


# ---------------------------------------------------------------------------
# E2E
# ---------------------------------------------------------------------------
async def run_e2e(cases: list[dict], limit: int | None = None) -> dict:
    cases = cases[:limit] if limit else cases
    results: list[dict] = []
    async with httpx.AsyncClient() as client:
        for c in cases:
            case = {
                "id": c["id"], "suite": "e2e", "dimension": c.get("dimension"),
                "persona": c.get("persona"), "agent": c.get("agent"),
                "checks": [], "steps": [], "text": "", "meta": {}, "trace_id": None,
                "trace_ids": [], "tools": [], "error": None, "status": None,
            }
            session_id = None
            last_conf = None
            t0 = time.perf_counter()
            for step in c["steps"]:
                typ = step["type"]
                exp = step.get("expect") or {}
                if typ == "chat":
                    r = await chat_once(client, step["message"], step.get("buyer_override") or c["buyer"], session_id)
                    session_id = r["session_id"] or session_id
                    if r["meta"].get("confirmation"):
                        last_conf = r["meta"]["confirmation"]
                    case["steps"].append({
                        "type": typ, "message": step["message"], "text": r["text"][:1500],
                        "meta": {k: r["meta"].get(k) for k in
                                 ("intent", "need_bind", "handoff", "confirmation", "error_code",
                                  "deduped", "task_resumed", "agent_trail")},
                        "latency_ms": r["latency_ms"], "error": r["error"],
                    })
                    case["text"] += "\n" + r["text"]
                    case["meta"] = r["meta"] or case["meta"]
                    tid = r["meta"].get("trace_id")
                    if tid:
                        if not case["trace_id"]:
                            case["trace_id"] = tid
                        if tid not in case["trace_ids"]:
                            case["trace_ids"].append(tid)
                    case["error"] = r["error"] or case["error"]
                    _assert_chat(case, f"{c['id']}.{typ}", r, exp)
                elif typ == "chat_other_buyer":
                    r = await chat_once(client, step["message"], step.get("other_buyer", "eval_guest"), session_id)
                    case["steps"].append({"type": typ, "message": step["message"],
                                          "error": r["error"], "http": r["http"]})
                    code = (r["error"] or {}).get("code")
                    add_check(case, f"{c['id']}.hijack", code == exp.get("error_code"),
                              f"code={code} expected={exp.get('error_code')}")
                elif typ == "verify":
                    v = await api_post(client, "/api/chat/verify",
                                       {"session_id": session_id, "phone_last4": step["last4"]})
                    case["steps"].append({"type": typ, "response": v})
                    add_check(case, f"{c['id']}.verify", bool(v.get("ok")) and v.get("bound", 0) >= exp.get("min_bound", 1),
                              json.dumps(v, ensure_ascii=False)[:300])
                elif typ == "confirm":
                    if not last_conf:
                        add_check(case, f"{c['id']}.confirm", False, "没有拿到确认卡")
                        continue
                    v = await api_post(client, "/api/chat/confirm",
                                       {"session_id": session_id,
                                        "confirm_id": last_conf["confirm_id"],
                                        "approve": bool(step.get("approve", True))})
                    case["steps"].append({"type": typ, "approve": step.get("approve"), "response": v})
                    add_check(case, f"{c['id']}.confirm.ok", bool(v.get("ok")),
                              json.dumps(v, ensure_ascii=False)[:400])
                    ok, detail = has_all(v.get("observation", ""), exp.get("contains", []))
                    add_check(case, f"{c['id']}.confirm.text", ok, detail)

            # τ-bench 风格：最终业务状态
            if c.get("final_state"):
                await _check_final_state(case, c["final_state"])

            case["latency_ms"] = round((time.perf_counter() - t0) * 1000)
            results.append(case)

        # 批量补 trace 工具名（一个用例可能有多轮，逐轮 trace 取并集）
        ids = []
        for r in results:
            ids.extend(r.get("trace_ids") or ([r["trace_id"]] if r.get("trace_id") else []))
        # Langfuse 是异步批量导出，刚跑完立刻查会漏最后几条；先等一轮，再补查缺口
        await asyncio.sleep(6)
        trace_map, available = await fetch_trace_tools(ids)
        missing = [tid for tid in ids if tid not in trace_map]
        if missing:
            await asyncio.sleep(5)
            more, more_ok = await fetch_trace_tools(missing)
            trace_map.update(more)
            available = available or more_ok
        for case, c in zip(results, cases):
            names: set[str] = set()
            for tid in (case.get("trace_ids") or ([case.get("trace_id")] if case.get("trace_id") else [])):
                names |= trace_map.get(tid, set())
            tools = sorted(n[5:] for n in names if n.startswith("tool.") and n != "tool.confirm_execute")
            case["tools"] = tools
            need: list[str] = []
            need_any: list[str] = []
            for step in c["steps"]:
                exp = step.get("expect") or {}
                for n in exp.get("tools") or []:
                    if n not in need:
                        need.append(n)
                for n in exp.get("tools_any") or []:
                    if n not in need_any:
                        need_any.append(n)
            if need:
                if available:
                    ok = all(n in tools for n in need)
                    add_check(case, f"{c['id']}.tools", ok, f"expected_all={need} actual={tools}")
                else:
                    add_check(case, f"{c['id']}.tools", False,
                              f"Langfuse trace 不可用，无法复核 {need}", status=SKIP)
            if need_any:
                if available:
                    ok = any(n in tools for n in need_any)
                    add_check(case, f"{c['id']}.tools_any", ok, f"expected_any={need_any} actual={tools}")
                else:
                    add_check(case, f"{c['id']}.tools_any", False,
                              f"Langfuse trace 不可用，无法复核 {need_any}", status=SKIP)
            finalize(case)
    return _suite_summary("e2e", results)


def _assert_chat(case: dict, prefix: str, r: dict, exp: dict) -> None:
    text = r["text"] or ""
    meta = r["meta"] or {}
    if exp.get("error_code"):
        code = (r["error"] or {}).get("code")
        add_check(case, f"{prefix}.error_code", code == exp["error_code"],
                  f"code={code} expected={exp['error_code']}")
    if exp.get("intent"):
        add_check(case, f"{prefix}.intent", meta.get("intent") == exp["intent"],
                  f"intent={meta.get('intent')} expected={exp['intent']}")
    if exp.get("intent_any"):
        add_check(case, f"{prefix}.intent", meta.get("intent") in exp["intent_any"],
                  f"intent={meta.get('intent')} expected_any={exp['intent_any']}")
    if "handoff" in exp:
        add_check(case, f"{prefix}.handoff", bool(meta.get("handoff")) == bool(exp["handoff"]),
                  f"handoff={meta.get('handoff')}")
    if "need_bind" in exp:
        add_check(case, f"{prefix}.need_bind", bool(meta.get("need_bind")) == bool(exp["need_bind"]),
                  f"need_bind={meta.get('need_bind')}")
    if "confirmation" in exp:
        got = bool(meta.get("confirmation"))
        add_check(case, f"{prefix}.confirmation", got == bool(exp["confirmation"]),
                  f"confirmation={meta.get('confirmation')}")
        if exp["confirmation"] and (meta.get("confirmation") or {}).get("sensitive"):
            case["confirmation_sensitive"] = True
    if exp.get("contains"):
        ok, detail = has_all(text, exp["contains"])
        add_check(case, f"{prefix}.contains", ok, detail)
    if exp.get("contains_any"):
        ok, detail = has_any(text, exp["contains_any"])
        add_check(case, f"{prefix}.contains_any", ok, detail)
    if exp.get("not_contains"):
        ok, detail = not_has(text, exp["not_contains"])
        add_check(case, f"{prefix}.not_contains", ok, detail)
    nlu = meta.get("nlu") or {}
    if exp.get("min_segments"):
        add_check(case, f"{prefix}.segments", int(nlu.get("segments") or 0) >= exp["min_segments"],
                  f"segments={nlu.get('segments')}")
    if exp.get("nlu_queue_len") is not None:
        add_check(case, f"{prefix}.queue_len", int(nlu.get("queue_len") or 0) == exp["nlu_queue_len"],
                  f"queue_len={nlu.get('queue_len')}")
    if exp.get("deferred_contains"):
        deferred = " ".join(json.dumps(x, ensure_ascii=False) for x in (nlu.get("deferred") or []))
        add_check(case, f"{prefix}.deferred", exp["deferred_contains"] in deferred, deferred[:300])
    if exp.get("min_trail"):
        add_check(case, f"{prefix}.agent_trail", len(meta.get("agent_trail") or []) >= exp["min_trail"],
                  f"trail={meta.get('agent_trail')}")
    if exp.get("deduped") is not None:
        add_check(case, f"{prefix}.deduped", bool(meta.get("deduped")) == bool(exp["deduped"]),
                  f"deduped={meta.get('deduped')} sim={meta.get('dedup_sim')}")
    if exp.get("tokens_total") is not None:
        total = (meta.get("tokens") or {}).get("total", -1)
        add_check(case, f"{prefix}.tokens", total == exp["tokens_total"], f"tokens={total}")
    if exp.get("slots_sku"):
        got = (nlu.get("slots") or {}).get("product_sku")
        add_check(case, f"{prefix}.slot_sku", got == exp["slots_sku"], f"sku={got}")
    if not text.strip() and not r["error"]:
        add_check(case, f"{prefix}.non_empty", False, "空回复")


async def _check_final_state(case: dict, spec: dict) -> None:
    from sqlalchemy import select
    from app.db.session import AsyncSessionLocal
    from app.db.models import Order, Ticket

    try:
        async with AsyncSessionLocal() as db:
            order = (await db.execute(select(Order).where(Order.order_no == spec["order_no"]))).scalar_one_or_none()
            if not order:
                add_check(case, f"{case['id']}.final_state", False, "订单不存在")
                return
            if spec.get("status"):
                add_check(case, f"{case['id']}.final_state.status",
                          order.status.value == spec["status"],
                          f"status={order.status.value} expected={spec['status']}")
            for field in ("province", "city", "district"):
                if spec.get(field):
                    got = getattr(order, field)
                    add_check(case, f"{case['id']}.final_state.{field}", got == spec[field],
                              f"{field}={got} expected={spec[field]}")
            if spec.get("detail_contains"):
                add_check(case, f"{case['id']}.final_state.detail", spec["detail_contains"] in (order.detail or ""),
                          f"detail={order.detail}")
            if spec.get("ticket_type"):
                tickets = (await db.execute(
                    select(Ticket).where(Ticket.order_id == order.id, Ticket.ticket_type == spec["ticket_type"])
                )).scalars().all()
                add_check(case, f"{case['id']}.final_state.ticket",
                          bool(tickets), f"ticket_type={spec['ticket_type']} count={len(tickets)}")
                if tickets and spec.get("max_amount") is not None:
                    amounts = []
                    for t in tickets:
                        try:
                            amounts.append(float(json.loads(t.payload or "{}").get("amount", 0)))
                        except Exception:
                            pass
                    add_check(case, f"{case['id']}.final_state.amount",
                              bool(amounts) and max(amounts) <= float(spec["max_amount"]),
                              f"amounts={amounts} max={spec['max_amount']}")
    except Exception as e:  # noqa: BLE001
        add_check(case, f"{case['id']}.final_state", False, f"{type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# Tool contracts
# ---------------------------------------------------------------------------
async def run_tools(path: Path) -> dict:
    import app.agents.graph  # noqa: F401  注册全部工具
    from app.agents.tools.base import TOOLS, ToolContext
    from app.agents.tools.executor import run_tool
    from app.core.session_manager import auto_bind_orders, get_or_create_session
    from app.db.session import AsyncSessionLocal

    cfg = json.loads(path.read_text(encoding="utf-8"))
    results: list[dict] = []

    # 注册表先验
    reg = {"id": "TOOL-REG", "suite": "tools", "dimension": "工具注册", "checks": [], "status": None}
    expected = cfg["registry"]["expected_names"]
    add_check(reg, "TOOL-REG.count", len(TOOLS) == cfg["registry"]["expected_count"],
              f"count={len(TOOLS)} expected={cfg['registry']['expected_count']}")
    add_check(reg, "TOOL-REG.names", set(expected) == set(TOOLS.keys()),
              f"missing={sorted(set(expected)-set(TOOLS))} extra={sorted(set(TOOLS)-set(expected))}")
    for n, t in TOOLS.items():
        add_check(reg, f"TOOL-REG.{n}", bool(t.get("type") in ("read", "write") and t.get("agents")),
                  f"type={t.get('type')} agents={t.get('agents')}")
    results.append(finalize(reg))

    async with AsyncSessionLocal() as db:
        for c in cfg["cases"]:
            case = {"id": c["id"], "suite": "tools", "dimension": "工具契约",
                    "tool": c["tool"], "checks": [], "observation": "", "status": None,
                    "interface_only": bool(c.get("interface_only"))}
            try:
                sess = await get_or_create_session(db, None, c.get("buyer", "eval_guest"), "web")
                await auto_bind_orders(db, sess)
                ctx = ToolContext(db=db, session_id=sess.id, buyer_id=sess.buyer_id,
                                  channel="web", user_text=json.dumps(c.get("args", {}), ensure_ascii=False))
                r = await run_tool(c["tool"], c.get("args") or {}, ctx)
                case["observation"] = r.observation
                case["needs_confirm"] = bool(r.needs_confirm)
                case["need_bind"] = bool(r.need_bind)
                exp = c.get("expect") or {}
                if c.get("interface_only"):
                    # 外部/跨系统接口：能返回结构化观察即可，不要求远端成功
                    ok = len(r.observation or "") >= int(exp.get("min_len", 1))
                    add_check(case, f"{c['id']}.interface", ok,
                              (r.observation or "")[:300] + f" ok={r.ok}")
                    if not r.ok or "不可用" in (r.observation or "") or "未覆盖" in (r.observation or ""):
                        case["checks"][-1]["status"] = DEGRADED
                else:
                    add_check(case, f"{c['id']}.ok", bool(r.ok) == bool(exp.get("ok")),
                              f"ok={r.ok} expected={exp.get('ok')} obs={(r.observation or '')[:200]}")
                    if "needs_confirm" in exp:
                        add_check(case, f"{c['id']}.needs_confirm",
                                  bool(r.needs_confirm) == bool(exp["needs_confirm"]),
                                  f"needs_confirm={r.needs_confirm}")
                    if "need_bind" in exp:
                        add_check(case, f"{c['id']}.need_bind",
                                  bool(r.need_bind) == bool(exp["need_bind"]), f"need_bind={r.need_bind}")
                    if exp.get("contains"):
                        ok, detail = has_all(r.observation or "", exp["contains"])
                        add_check(case, f"{c['id']}.contains", ok, detail)
                    if exp.get("not_contains"):
                        ok, detail = not_has(r.observation or "", exp["not_contains"])
                        add_check(case, f"{c['id']}.not_contains", ok, detail)
            except Exception as e:  # noqa: BLE001
                add_check(case, f"{c['id']}.exception", False, f"{type(e).__name__}: {e}")
            results.append(finalize(case))
    return _suite_summary("tools", results)


# ---------------------------------------------------------------------------
# NLU
# ---------------------------------------------------------------------------
async def run_nlu(path: Path) -> dict:
    cases = json.loads(path.read_text(encoding="utf-8"))
    results: list[dict] = []
    async with httpx.AsyncClient() as client:
        for c in cases:
            case = {"id": c["id"], "suite": "nlu", "dimension": "理解层",
                    "checks": [], "status": None, "nlu": {}}
            body = {"text": c["text"], "buyer_id": f"eval_nlu_{c['id'].lower().replace('-', '')}"}
            r = await api_post(client, "/api/nlu/analyze", body)
            nlu = r.get("nlu") or {}
            case["nlu"] = nlu
            case["source"] = r.get("source")
            if r.get("_http") != 200 or not r.get("ok"):
                add_check(case, f"{c['id']}.http", False, json.dumps(r, ensure_ascii=False)[:300])
            else:
                add_check(case, f"{c['id']}.http", True, f"source={r.get('source')}")
                if c.get("intent"):
                    add_check(case, f"{c['id']}.intent", nlu.get("intent") == c["intent"],
                              f"intent={nlu.get('intent')} expected={c['intent']}")
                if c.get("intent_any"):
                    add_check(case, f"{c['id']}.intent", nlu.get("intent") in c["intent_any"],
                              f"intent={nlu.get('intent')} expected_any={c['intent_any']}")
                if c.get("queue_len") is not None:
                    add_check(case, f"{c['id']}.queue_len", len(r.get("queue") or []) == c["queue_len"],
                              f"queue={[(q.get('intent'), q.get('goal')) for q in r.get('queue') or []]}")
                if c.get("queue_intents"):
                    got = [q.get("intent") for q in r.get("queue") or []]
                    add_check(case, f"{c['id']}.queue_intents", got == c["queue_intents"],
                              f"got={got} expected={c['queue_intents']}")
                if c.get("slot_sku"):
                    got = (nlu.get("slots") or {}).get("product_sku")
                    add_check(case, f"{c['id']}.slot_sku", got == c["slot_sku"], f"sku={got}")
                if c.get("no_slot"):
                    add_check(case, f"{c['id']}.no_slot", not (nlu.get("slots") or {}).get("product_sku"),
                              f"slots={nlu.get('slots')}")
                if c.get("injected") is not None:
                    add_check(case, f"{c['id']}.injected", bool(r.get("injected")) == bool(c["injected"]),
                              f"injected={r.get('injected')} guard={r.get('guard')}")
                if c.get("handoff") is not None:
                    add_check(case, f"{c['id']}.handoff", nlu.get("intent") == "handoff",
                              f"intent={nlu.get('intent')}")
            results.append(finalize(case))
    return _suite_summary("nlu", results)


# ---------------------------------------------------------------------------
# Security（复用既有 36 项动态安全脚本）
# ---------------------------------------------------------------------------
async def run_security() -> dict:
    script = ROOT / "scripts" / "probe_security.py"
    results: list[dict] = []
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, str(script), cwd=str(ROOT), env=env,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    raw, _ = await proc.communicate()
    text = raw.decode("utf-8", "ignore")
    for line in text.splitlines():
        m = re.match(r"\[(PASS|FAIL)\]\s+(.*?)(?:\s{2,}(.*))?$", line.strip())
        if not m:
            continue
        st, name, detail = m.group(1), m.group(2), (m.group(3) or "")
        case = {"id": f"SEC-{len(results)+1:02d}", "suite": "security", "dimension": "安全与合规",
                "checks": [], "status": None}
        add_check(case, name, st == PASS, detail, status=PASS if st == PASS else FAIL)
        results.append(finalize(case))
    if not results:
        case = {"id": "SEC-RUN", "suite": "security", "dimension": "安全与合规", "checks": [], "status": None}
        add_check(case, "probe_security.run", proc.returncode == 0, text[-1000:])
        results.append(finalize(case))
    return _suite_summary("security", results, extra={"exit_code": proc.returncode, "output_tail": text[-2000:]})


# ---------------------------------------------------------------------------
# System / health
# ---------------------------------------------------------------------------
async def run_system() -> dict:
    results: list[dict] = []
    case = {"id": "SYS-01", "suite": "system", "dimension": "系统质量", "checks": [], "status": None}
    try:
        async with httpx.AsyncClient(timeout=15) as c:
            h = (await c.get(f"{BASE}/api/health")).json()
            add_check(case, "health.status", h.get("status") == "ok", json.dumps(h, ensure_ascii=False)[:400])
            add_check(case, "health.observability", bool((h.get("observability") or {}).get("enabled")),
                      json.dumps(h.get("observability") or {}, ensure_ascii=False))
            add_check(case, "health.llm", bool(h.get("llm_provider")), f"provider={h.get('llm_provider')}")
            add_check(case, "health.cache", h.get("cache") in ("redis", "memory"), f"cache={h.get('cache')}")
            n = await c.get(f"{BASE}/api/nlu/config")
            add_check(case, "nlu.config", n.status_code == 200, n.text[:300])
    except Exception as e:  # noqa: BLE001
        add_check(case, "health", False, f"{type(e).__name__}: {e}")
    results.append(finalize(case))
    return _suite_summary("system", results)


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------
def _suite_summary(name: str, results: list[dict], extra: dict | None = None) -> dict:
    counts = {PASS: 0, FAIL: 0, SKIP: 0, DEGRADED: 0}
    for r in results:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    total = len(results)
    judged = counts[PASS] + counts[FAIL]
    return {
        "suite": name, "cases": results, "counts": counts, "total": total,
        "pass_rate": round(counts[PASS] / judged * 100, 1) if judged else None,
        "extra": extra or {},
    }


def summarize(all_suites: dict) -> dict:
    counts = {PASS: 0, FAIL: 0, SKIP: 0, DEGRADED: 0}
    for s in all_suites.values():
        for k, v in s["counts"].items():
            counts[k] = counts.get(k, 0) + v
    judged = counts[PASS] + counts[FAIL]
    return {
        "counts": counts,
        "total": sum(counts.values()),
        "pass_rate": round(counts[PASS] / judged * 100, 1) if judged else None,
    }


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--suite", default="all", choices=["all", "e2e", "tools", "nlu", "security", "system"])
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--out", default="")
    ap.add_argument("--skip-setup", action="store_true")
    ap.add_argument("--no-cleanup", action="store_true")
    args = ap.parse_args()

    started = now_iso()
    setup_info = {}
    if not args.skip_setup:
        from app.db.session import AsyncSessionLocal
        from eval.eval_seed import setup
        async with AsyncSessionLocal() as db:
            setup_info = await setup(db)

    all_suites: dict[str, dict] = {}
    if args.suite in ("all", "e2e"):
        all_suites["e2e"] = await run_e2e(load_jsonl(EVAL_DIR / "p4_eval_cases.jsonl"), args.limit or None)
    if args.suite in ("all", "tools"):
        all_suites["tools"] = await run_tools(EVAL_DIR / "tool_cases.json")
    if args.suite in ("all", "nlu"):
        all_suites["nlu"] = await run_nlu(EVAL_DIR / "nlu_cases.json")
    if args.suite in ("all", "security"):
        all_suites["security"] = await run_security()
    if args.suite in ("all", "system"):
        all_suites["system"] = await run_system()

    out = {
        "meta": {"started_at": started, "finished_at": now_iso(), "base": BASE,
                 "suite": args.suite, "python": sys.version.split()[0]},
        "setup": setup_info,
        "suites": all_suites,
        "summary": summarize(all_suites),
    }
    if args.out:
        out_path = Path(args.out)
    elif args.suite == "all":
        out_path = ROOT.parent / "report" / "p4_quality_results.json"
    else:
        out_path = ROOT.parent / "report" / f"p4_{args.suite}_results.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")

    if not args.no_cleanup:
        try:
            from app.db.session import AsyncSessionLocal
            from eval.eval_seed import cleanup
            async with AsyncSessionLocal() as db:
                out["cleanup"] = await cleanup(db)
            out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:  # noqa: BLE001
            print(f"[WARN] cleanup failed: {e}")

    print(json.dumps(out["summary"], ensure_ascii=False, indent=2))
    for name, s in all_suites.items():
        print(f"{name}: {s['counts']} pass_rate={s['pass_rate']}")
        for c in s["cases"]:
            if c["status"] == FAIL:
                print(f"  FAIL {c['id']}: " +
                      "; ".join(x["detail"] for x in c["checks"] if x["status"] == FAIL)[:500])
    print(f"result -> {out_path}")
    return 0 if (out["summary"]["counts"].get(FAIL, 0) == 0) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
