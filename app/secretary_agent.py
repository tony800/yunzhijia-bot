from __future__ import annotations

import json
import logging
from datetime import datetime

from openai import OpenAI

from app import db, kb_service
from app.config import settings
from app.tools import TOOL_SCHEMAS, execute_tool

logger = logging.getLogger("yunzhijia_bot")

MAX_TOOL_ROUNDS = 5


def handle_with_secretary_agent(
    user_text: str,
    *,
    operator_openid: str = "",
    operator_name: str = "",
    group_id: str = "",
) -> str:
    """Multi-turn AI R&D Secretary powered by OpenAI Tool Calling + KB + Group Memory."""
    if not (settings.llm_api_key and settings.llm_base_url and settings.llm_model):
        # 未配置大模型时优雅降级：联合检索群记忆 + 主知识库
        mem_hits = db.search_group_memories(user_text, limit=3)
        kb_hits = kb_service.search_kb(user_text, top_k=4)
        parts: list[str] = []
        if mem_hits:
            parts.append("【群共享记忆】\n" + "\n".join(f"• {m['title']}：{m['content']}" for m in mem_hits))
        if kb_hits:
            parts.append(
                "【知识库命中】\n"
                + "\n".join(f"• {h['title']}：{h['body'][:200]}（出处：{h['source']}）" for h in kb_hits[:3])
            )
        if parts:
            return "\n\n".join(parts)
        return "尚未配置公司大模型 API（LLM_BASE_URL/LLM_API_KEY/LLM_MODEL），且未检索到直接匹配的本地记忆或知识条目。"

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S (%A)")
    session_key = f"{group_id}:{operator_openid or operator_name}"
    history = db.get_session_messages(session_key)

    system_prompt = (
        f"你是研发群（包含领导、产品、开发、测试）的【AI 研发秘书】。\n"
        f"当前时间：{now_str}\n"
        f"当前提问人：{operator_name or operator_openid}\n\n"
        "你的工作准则：\n"
        "1. 像真人秘书一样主动把事办妥：遇到模糊请求（如约会议但未定房间/时间）先调用工具查现状再追问确认；遇到复合请求可连续调用多个工具一次办完。\n"
        "2. 回答业务/技术问题时，必须先调用 search_knowledge，严格依据检索结果作答并附上出处路径；查不到就直说未覆盖，绝不编造。\n"
        "3. 群内所有人均可编辑或取消公共任务与备忘；创建带截止时间的任务时，系统会自动生成到点提醒。\n"
        "4. 表达简洁清晰、适配云之家群聊阅读：对进展汇总类问题结论先行、条理分明（不做个人绩效排名）；回复正文不要自己加 @提问人 前缀，系统会自动添加。"
    )

    messages: list[dict] = [{"role": "system", "content": system_prompt}, *history, {"role": "user", "content": user_text}]
    client = OpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key, timeout=settings.llm_timeout)

    final_reply = ""
    try:
        for _ in range(MAX_TOOL_ROUNDS):
            resp = client.chat.completions.create(
                model=settings.llm_model,
                messages=messages,
                tools=TOOL_SCHEMAS,
                tool_choice="auto",
                temperature=0.2,
            )
            msg = resp.choices[0].message
            tool_calls = getattr(msg, "tool_calls", None)
            if not tool_calls:
                final_reply = (msg.content or "").strip()
                break

            messages.append(
                {
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": [
                        {
                            "id": tc.id,
                            "type": "function",
                            "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                        }
                        for tc in tool_calls
                    ],
                }
            )
            for tc in tool_calls:
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                result_str = execute_tool(
                    tc.function.name,
                    args,
                    operator_openid=operator_openid,
                    operator_name=operator_name,
                    group_id=group_id,
                )
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": result_str})

        if not final_reply:
            final_reply = "已处理完毕，请查看群内最新状态。"
    except Exception as exc:
        logger.exception("AI 秘书引擎调用异常: %s", exc)
        return kb_service.answer_with_kb(user_text)

    # 持久化简化版多轮历史（仅保留 user / assistant 文本轮次，避免 tool_call 过长）
    new_history = [*history, {"role": "user", "content": user_text}, {"role": "assistant", "content": final_reply}]
    db.save_session_messages(session_key, new_history)
    return final_reply
