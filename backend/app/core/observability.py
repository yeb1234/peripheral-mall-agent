"""可观测层：Langfuse v4（OpenTelemetry）+ token 计量 + 跨系统 trace 关联。

设计原则
--------
1. **观测不能成为故障点**：没装 SDK、没配 key、Langfuse 挂了，一律降级为 no-op，
   业务链路（对话/工具/写操作）照常跑，只在启动日志里说明原因。
2. **一次对话 = 一个 trace**：`chat_turn` 开根 span，节点/工具/模型调用都是子 span，
   前端与日志拿到同一个 `trace_id`，可以在 Langfuse 里一键回放整轮。
3. **token 计量落在 generation 上**：统一在 `OpenAIClient._create` 这一个入口读
   `response.usage`，写进 Langfuse 的 `usage_details`，trace 会自动汇总
   input/output/total，跨模型、跨轮次都能对账。
4. **跨系统靠 trace 上下文，不靠日志时间**：
   - 入站：接受 `traceparent` / `X-Trace-Id` / `X-Task-Id`，沿用调用方 trace；
   - 出站：调 P3（MCP）/ P6（HTTP）时注入 W3C `traceparent` 与 `X-Trace-Id`，
     下游只要接 OTel 就能接到同一棵树上；
   - 日志：每轮固定打印 `trace_id=... task_id=... session_id=...`，可直接 grep 对齐。
"""
from __future__ import annotations

import contextlib
import contextvars
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterator

from app.config import settings

logger = logging.getLogger("observability")

_client: Any = None
_ready = False
_reason = ""

_TURN: contextvars.ContextVar["Turn | None"] = contextvars.ContextVar("obs_turn", default=None)

_UNSET = object()


# ---------------------------------------------------------------------------
# 初始化 / 降级
# ---------------------------------------------------------------------------

def _enabled_flag() -> bool:
    return bool(getattr(settings, "LANGFUSE_ENABLED", False))


def _ensure() -> Any:
    """懒初始化 Langfuse 客户端；失败只记一次日志并永久降级。"""
    global _client, _ready, _reason
    if _ready:
        return _client
    _ready = True
    if not _enabled_flag():
        _reason = "LANGFUSE_ENABLED=false"
        return None
    pub = (getattr(settings, "LANGFUSE_PUBLIC_KEY", "") or "").strip()
    sec = (getattr(settings, "LANGFUSE_SECRET_KEY", "") or "").strip()
    if not pub or not sec:
        _reason = "未配置 LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY"
        logger.info("[OBS] Langfuse 未启用：%s（观测降级为 no-op）", _reason)
        return None
    try:
        from langfuse import Langfuse

        client = Langfuse(
            host=(settings.LANGFUSE_HOST or "").strip() or None,
            public_key=pub,
            secret_key=sec,
            environment=getattr(settings, "LANGFUSE_ENVIRONMENT", "p4gear") or None,
            release=getattr(settings, "LANGFUSE_RELEASE", "") or None,
            sample_rate=float(getattr(settings, "LANGFUSE_SAMPLE_RATE", 1.0) or 1.0),
        )
        if not client.auth_check():
            _reason = "auth_check 失败（host/key 不匹配）"
            logger.warning("[OBS] Langfuse 鉴权失败：%s，观测降级为 no-op", _reason)
            return None
        _client = client
        logger.info(
            "[OBS] Langfuse 已接入 host=%s env=%s release=%s",
            settings.LANGFUSE_HOST, settings.LANGFUSE_ENVIRONMENT, settings.LANGFUSE_RELEASE,
        )
        return _client
    except Exception as exc:  # noqa: BLE001 - 观测初始化绝不影响业务启动
        _reason = f"{type(exc).__name__}: {exc}"
        logger.warning("[OBS] Langfuse 初始化失败：%s，观测降级为 no-op", _reason)
        return None


def enabled() -> bool:
    return _ensure() is not None


def disabled_reason() -> str:
    _ensure()
    return _reason


def status() -> dict:
    """给 /api/health 与设置页展示用的轻量状态。"""
    return {
        "enabled": enabled(),
        "host": getattr(settings, "LANGFUSE_HOST", ""),
        "environment": getattr(settings, "LANGFUSE_ENVIRONMENT", ""),
        "reason": _reason,
    }


def flush() -> None:
    c = _ensure()
    if c is not None:
        try:
            c.flush()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------------------
# trace id：入站沿用、无则生成；任务号可确定性派生
# ---------------------------------------------------------------------------

def trace_id_from_traceparent(value: str | None) -> str | None:
    """从 W3C traceparent 取 trace-id（32 hex）。格式非法返回 None。"""
    if not value:
        return None
    parts = str(value).strip().split("-")
    if len(parts) >= 4 and len(parts[1]) == 32:
        try:
            int(parts[1], 16)
            return parts[1].lower()
        except ValueError:
            return None
    return None


def _valid_trace_id(value: str | None) -> str | None:
    if not value:
        return None
    v = str(value).strip().lower()
    if len(v) == 32:
        try:
            int(v, 16)
            return v
        except ValueError:
            return None
    return None


def resolve_trace_id(headers: Any) -> str | None:
    """入站解析顺序：traceparent → X-Trace-Id → X-Task-Id（确定性派生）→ 新建。"""
    if not enabled():
        return None
    tp = trace_id_from_traceparent(headers.get("traceparent"))
    if tp:
        return tp
    tid = _valid_trace_id(headers.get("x-trace-id"))
    if tid:
        return tid
    task_hint = (headers.get("x-task-id") or "").strip()
    if task_hint:
        return new_trace_id(seed=f"task:{task_hint}")
    return uuid.uuid4().hex


def new_trace_id(seed: str | None = None) -> str | None:
    c = _ensure()
    if c is None:
        return None
    try:
        return c.create_trace_id(seed=seed) if seed else uuid.uuid4().hex
    except Exception:  # noqa: BLE001
        return uuid.uuid4().hex


def trace_url(trace_id: str | None) -> str | None:
    c = _ensure()
    if c is None or not trace_id:
        return None
    try:
        return c.get_trace_url(trace_id=trace_id)
    except Exception:  # noqa: BLE001
        return None


def current_trace_id() -> str | None:
    c = _ensure()
    if c is None:
        return None
    try:
        return c.get_current_trace_id()
    except Exception:  # noqa: BLE001
        return None


def in_turn() -> bool:
    """当前是否处在一轮对话的 turn 内（不触发 Langfuse 初始化）。"""
    return _TURN.get() is not None


# ---------------------------------------------------------------------------
# span / generation
# ---------------------------------------------------------------------------

class Observation:
    """对 Langfuse span 的薄包装，所有异常都吞掉（观测不影响业务）。"""

    def __init__(self, span: Any) -> None:
        self._span = span

    def update(self, **kwargs: Any) -> None:
        clean = {k: v for k, v in kwargs.items() if v is not None}
        if not clean:
            return
        try:
            self._span.update(**clean)
        except Exception:  # noqa: BLE001
            pass

    def usage(self, details: dict | None, *, model: str | None = None) -> None:
        if not details:
            return
        try:
            self._span.update(usage_details={k: int(v) for k, v in details.items() if v is not None})
        except Exception:  # noqa: BLE001
            pass

    def error(self, exc: BaseException) -> None:
        self.update(level="ERROR", status_message=f"{type(exc).__name__}: {exc}"[:400])


@dataclass
class Turn:
    trace_id: str | None
    span: Any = None
    usage: dict = field(default_factory=lambda: {"input": 0, "output": 0, "total": 0})
    output: Any = None
    task_id: str | None = None

    def set_output(self, value: Any) -> None:
        # 关闭正文采集时，只保留结构（intent/task_id/tokens 在 annotate/metadata 里），
        # 不把回复正文写进 trace。
        self.output = value if capture_enabled() else None

    def add_usage(self, details: dict | None) -> None:
        if not details:
            return
        for k in ("input", "output", "total"):
            try:
                self.usage[k] += int(details.get(k) or 0)
            except (TypeError, ValueError):
                continue

    def annotate(self, **meta: Any) -> None:
        """把 task_id / session_id / intent 等写到 trace 元数据，供 UI 过滤与跨系统对齐。"""
        if self.span is None:
            return
        otel = getattr(self.span, "_otel_span", None)
        if otel is None:
            return
        for key, value in meta.items():
            if value is None or value == "":
                continue
            try:
                if key == "task_id":
                    self.task_id = str(value)
                attr = (
                    "langfuse.session.id" if key == "session_id"
                    else f"langfuse.trace.metadata.{key}"
                )
                otel.set_attribute(attr, value if isinstance(value, (bool, int, float)) else str(value))
            except Exception:  # noqa: BLE001
                continue


class _NoopObservation:
    def update(self, **_: Any) -> None:
        pass

    def usage(self, *_: Any, **__: Any) -> None:
        pass

    def error(self, *_: Any, **__: Any) -> None:
        pass


class _NoopTurn(Turn):
    def __init__(self) -> None:
        super().__init__(trace_id=None)

    def set_output(self, value: Any) -> None:
        pass

    def add_usage(self, details: dict | None) -> None:
        pass

    def annotate(self, **_: Any) -> None:
        pass


@contextlib.contextmanager
def turn(
    name: str = "chat.turn",
    *,
    trace_id: str | None = None,
    session_id: str | None = None,
    user_id: str | None = None,
    input: Any = None,
    tags: list[str] | None = None,
    metadata: dict | None = None,
) -> Iterator[Turn]:
    """开一轮对话的根 span；没有配置或 SDK 异常时返回 no-op，绝不拖挂业务。"""
    c = _ensure()
    if c is None:
        yield _NoopTurn()
        return

    tid = trace_id or uuid.uuid4().hex
    meta = {
        k: v for k, v in {"service": "p4gear-backend", **(metadata or {})}.items()
        if v is not None and v != ""
    }
    tag_list = ["p4gear", *(t for t in (tags or []) if t)]
    attr_cm = None
    span_cm = None
    span = None
    # 只保护「建 span」这一段：建不起来就整体降级；yield 之后的异常属于业务，原样抛出。
    try:
        try:
            from langfuse import propagate_attributes as _propagate
        except Exception:  # noqa: BLE001 - 旧版 SDK 没有该函数时退化为只写 span metadata
            _propagate = None
        attr_cm = (
            _propagate(
                session_id=session_id, user_id=user_id, tags=tag_list,
                metadata=meta, trace_name=name,
                environment=getattr(settings, "LANGFUSE_ENVIRONMENT", None),
            )
            if _propagate is not None else contextlib.nullcontext()
        )
        attr_cm.__enter__()
        span_cm = c.start_as_current_observation(
            name=name, as_type="agent", trace_context={"trace_id": tid},
            input=input, metadata=meta,
        )
        span = span_cm.__enter__()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[OBS] 根 span 创建失败，本轮降级：%s: %s", type(exc).__name__, exc)
        _safe_exit(span_cm)
        _safe_exit(attr_cm)
        yield _NoopTurn()
        return

    t = Turn(trace_id=tid, span=span)
    token = _TURN.set(t)
    try:
        yield t
    finally:
        _TURN.reset(token)
        t.annotate(task_id=t.task_id)
        try:
            span.update(output=t.output)
        except Exception:  # noqa: BLE001
            pass
        _safe_exit(span_cm)
        _safe_exit(attr_cm)


def _safe_exit(cm: Any, exc: BaseException | None = None) -> None:
    if cm is None:
        return
    try:
        cm.__exit__(type(exc) if exc else None, exc, None if exc is None else exc.__traceback__)
    except Exception:  # noqa: BLE001
        pass


@contextlib.contextmanager
def span(
    name: str,
    *,
    as_type: str = "span",
    input: Any = None,
    metadata: dict | None = None,
) -> Iterator[Observation]:
    c = _ensure()
    if c is None:
        yield _NoopObservation()
        return
    cm = None
    try:
        cm = c.start_as_current_observation(
            name=name, as_type=as_type, input=input, metadata=metadata,
        )
        sp = cm.__enter__()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[OBS] span %s 创建失败：%s", name, exc)
        _safe_exit(cm)
        yield _NoopObservation()
        return
    try:
        yield Observation(sp)
    finally:
        _safe_exit(cm)


@contextlib.contextmanager
def generation(
    name: str,
    *,
    model: str | None = None,
    input: Any = None,
    metadata: dict | None = None,
) -> Iterator[Observation]:
    c = _ensure()
    if c is None:
        yield _NoopObservation()
        return
    cm = None
    try:
        cm = c.start_as_current_observation(
            name=name, as_type="generation", model=model, input=input, metadata=metadata,
        )
        g = cm.__enter__()
    except Exception as exc:  # noqa: BLE001
        logger.debug("[OBS] generation %s 创建失败：%s", name, exc)
        _safe_exit(cm)
        yield _NoopObservation()
        return
    try:
        yield Observation(g)
    finally:
        _safe_exit(cm)


# ---------------------------------------------------------------------------
# token 计量
# ---------------------------------------------------------------------------

def usage_from_response(resp: Any) -> dict | None:
    """兼容 OpenAI SDK 对象与 dict；统一成 Langfuse 的 input/output/total。"""
    u = getattr(resp, "usage", None)
    if u is None and isinstance(resp, dict):
        u = resp.get("usage")
    if not u:
        return None

    def pick(*names: str) -> int | None:
        for n in names:
            try:
                v = u.get(n) if isinstance(u, dict) else getattr(u, n, None)
            except Exception:  # noqa: BLE001
                v = None
            if v is not None:
                try:
                    return int(v)
                except (TypeError, ValueError):
                    return None
        return None

    inp = pick("prompt_tokens", "input_tokens", "promptTokens")
    out = pick("completion_tokens", "output_tokens", "completionTokens")
    total = pick("total_tokens", "totalTokens")
    if inp is None and out is None and total is None:
        return None
    if total is None:
        total = (inp or 0) + (out or 0)
    return {"input": inp or 0, "output": out or 0, "total": total or 0}


def record_usage(details: dict | None, *, model: str | None = None) -> None:
    """写当前 generation 的 usage，并累加到本轮 turn（用于日志与 trace 汇总）。"""
    if not details:
        return
    c = _ensure()
    if c is not None:
        try:
            c.update_current_generation(usage_details={k: int(v) for k, v in details.items()})
        except Exception:  # noqa: BLE001
            pass
    t = _TURN.get()
    if t is not None:
        t.add_usage(details)


# ---------------------------------------------------------------------------
# 内容摘要（默认截断，可用 LANGFUSE_CAPTURE_PAYLOADS=false 关闭）
# ---------------------------------------------------------------------------

def capture_enabled() -> bool:
    return bool(getattr(settings, "LANGFUSE_CAPTURE_PAYLOADS", True))


def messages_digest(messages: list[dict] | None, *, limit: int = 1200) -> Any:
    if not capture_enabled():
        return {"messages": len(messages or []), "capture": "off"}
    out = []
    for m in (messages or [])[-6:]:
        content = str(m.get("content") or "")
        out.append({"role": m.get("role"), "content": content[:limit]})
    return out


def response_text(resp: Any, *, limit: int = 1200) -> str | None:
    if not capture_enabled():
        return None
    try:
        msg = resp.choices[0].message
    except (AttributeError, IndexError, TypeError):
        return None
    text = getattr(msg, "content", None) or getattr(msg, "reasoning_content", None) or ""
    return str(text)[:limit] or None


# ---------------------------------------------------------------------------
# 跨系统传播
# ---------------------------------------------------------------------------

def outbound_headers() -> dict[str, str]:
    """给 P3/P6 等内部系统的出站请求带上 trace 上下文。"""
    if not enabled():
        return {}
    headers: dict[str, str] = {}
    try:
        from opentelemetry.propagate import inject

        inject(headers)
    except Exception:  # noqa: BLE001
        pass
    tid = current_trace_id()
    if tid:
        headers["X-Trace-Id"] = tid
    t = _TURN.get()
    if t is not None and t.task_id:
        headers["X-Task-Id"] = t.task_id
    return headers


# ---------------------------------------------------------------------------
# LangGraph 节点包装
# ---------------------------------------------------------------------------

def traced_node(name: str, fn: Any) -> Any:
    """给图的每个节点套一层 agent span；节点返回值原样透传。"""

    async def _wrapped(state: dict) -> Any:
        with span(
            f"agent.{name}",
            as_type="agent",
            input={
                "user_input": (state.get("user_input") or "")[:300],
                "intent": state.get("intent"),
                "active_agent": state.get("active_agent"),
            },
            metadata={"node": name},
        ) as sp:
            out = await fn(state)
            if isinstance(out, dict):
                sp.update(output={
                    "intent": out.get("intent"),
                    "active_agent": out.get("active_agent"),
                    "handoff": out.get("handoff"),
                    "need_bind": out.get("need_bind"),
                    "confirmation": bool(out.get("confirmation")),
                    "reply": str(out.get("final_response") or "")[:300],
                    "observations": len(out.get("observations") or []),
                })
            else:
                sp.update(output={"result": str(out)[:300]})
            return out

    _wrapped.__name__ = getattr(fn, "__name__", name)
    _wrapped.__doc__ = getattr(fn, "__doc__", None)
    return _wrapped
