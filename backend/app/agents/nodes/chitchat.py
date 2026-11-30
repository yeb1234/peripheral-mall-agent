"""闲聊节点。"""
from __future__ import annotations

import re

from app.agents.llm import get_llm
from app.agents.prompts import CHITCHAT
from app.agents.state import AgentState
from app.core.errors import AppError, fallback_response

# 门店经营范围硬边界：P4Gear 只卖 3C 外设，不卖手机/整机。模型在闲聊里容易
# 把「支持手机连接」误说成「卖手机」，这里用确定性话术兜住，避免虚构商品。
_OUT_OF_SCOPE_RE = re.compile(r"(卖|有|做|经营).{0,6}(手机|笔记本|平板|电视|冰箱|空调)")
_PERIPHERAL_RE = re.compile(r"(键盘|鼠标|耳机|摄像头|扩展坞|手柄|外设|配件)")


async def chitchat(state: AgentState) -> AgentState:
    text = state.get("user_input", "") or ""
    if _OUT_OF_SCOPE_RE.search(text) and not _PERIPHERAL_RE.search(text):
        state["final_response"] = (
            "我们目前只做 P4Gear 外设：键盘、鼠标、耳机、摄像头、扩展坞和手柄，"
            "不卖手机、笔记本这类整机。如果您想找能连手机用的外设，告诉我用途，我帮您挑。"
        )
        return state

    llm = get_llm()
    # 闲聊也要带着用户记忆，但不能因此放松「不得编造事实」的硬约束
    ctx = state.get("memory_context") or ""
    system = CHITCHAT
    if ctx:
        system += (
            "\n\n【用户记忆与网站联动上下文（系统记录）】\n" + ctx[:1600]
            + "\n可据此个性化寒暄；只有这里明确记录的事实才可引用，其余一律不编造。"
        )
    # 闲聊刻意用「用户原话」而不是改写文本：寒暄的语气、语气词本身就是内容，
    # 规范化成「问候客服」反而会让回复变味。这也说明改写不是无差别套用，
    # 而是按意图决定用在哪个环节（工具选择/检索用改写，闲聊用原话）。
    nlu = state.get("nlu") or {}
    if nlu.get("needs_clarify"):
        system += "\n\n第一层理解认为本轮诉求信息不足，可自然地询问具体型号或订单，但不要假设任何事实。"
    try:
        reply = await llm.generate_reply(system, [], state.get("user_input", ""))
    except AppError as e:
        state["error_code"] = e.code.value
        state["final_response"] = fallback_response(e)
        state["handoff"] = True
        return state
    state["final_response"] = reply
    return state
