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
    session_key = f"grp:{group_id}" if group_id else f"dm:{operator_openid or operator_name or 'anon'}"
    history = db.get_session_messages(session_key)
    refs, _ = db.get_query_refs(session_key)
    refs_hint = f"\n当前群内最近一次查询序号列表：{json.dumps(refs, ensure_ascii=False)}" if refs else ""

    system_prompt = (
        f"你是研发群（包含领导、产品、开发、测试）的【AI 研发秘书】。\n"
        f"当前时间：{now_str}\n"
        f"当前提问人：{operator_name or operator_openid}{refs_hint}\n\n"
        "你的工作准则：\n"
        "1. 多轮接力与新任务识别：群内多轮上下文为全群共享（不同成员可以接着上一条消息回复）。"
        "请先判断当前发言是【接续上一轮未完成的任务/澄清/序号引用】还是【全新的独立任务】：\n"
        "   - 若是全新任务（如新发起一个无关的查知识、记新任务、存新链接等），请忽略上一轮未竟话题直接按新任务处理；\n"
        "   - 若是接续上一轮（如补充时间/人名、确认选项、回复第N条），请结合上一轮上下文继续执行。\n"
        "2. 像真人秘书一样自主判断并把事办妥：\n"
        "   - 用户发来一段或多条测试环境地址、账号、密码、跳板机、常用平台链接时，主动提取并调用 manage_team_links（upsert / batch_upsert）记住；后续被问到地址或密码时先查 manage_team_links 如实作答。\n"
        "   - 用户发来排班顺序、值班表、询问今天/明天谁值班或要求换班时，主动调用 manage_duty_roster 建表、查询或换班。\n"
        "   - 用户发来发版/上线检查清单、或说某几项已测完/审完时，主动调用 manage_checklist 建单或逐项勾选；当 all_done 为 true 时明确播报全部检查项已通过。\n"
        "   - 用户明确说记待办/新建任务时调用 manage_task；仅设定时提醒或备忘时调用 manage_memo。查询备忘默认看待提醒、查待办默认看未完成，除非用户明确要查全部或历史。\n"
        "3. 回答业务/技术问题时，必须先调用 search_knowledge，严格依据检索结果作答并附上出处路径；查不到就直说未覆盖，绝不编造。\n"
        "4. 备忘录与待办全群共享（无本人权限隔离），群内所有人均可编辑或删除（删除前需确认）；创建带截止时间的任务时，系统会自动生成到点提醒。\n"
        "5. 不支持会议与会议室相关功能（如查会议、查/订会议室、改/删会议），遇到此类请求请明确告知用户暂不支持会议功能，不要假装能约会议室或编造接口。\n"
        "6. 表达简洁清晰、适配云之家群聊阅读：对进展汇总类问题结论先行、条理分明（不做个人绩效排名）；回复正文不要自己加 @提问人 前缀，且不要使用任何 emoji 角标装饰。"
    )

    tagged_user_text = f"[{operator_name or operator_openid}] {user_text}"
    messages: list[dict] = [{"role": "system", "content": system_prompt}, *history, {"role": "user", "content": tagged_user_text}]

    final_reply = ""
    try:
        client = OpenAI(base_url=settings.llm_base_url, api_key=settings.llm_api_key, timeout=settings.llm_timeout)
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

    # 线程安全追加本轮对话（防止群内并发消息互相覆盖历史）
    db.append_session_turn(session_key, tagged_user_text, final_reply)
    return final_reply
