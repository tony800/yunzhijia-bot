from __future__ import annotations

import logging
import sqlite3
import sys
from pathlib import Path

from openai import OpenAI

from app.config import settings

logger = logging.getLogger("yunzhijia_bot")

# 复用智慧记知识库现有的中文分词器与 FTS5 查询构造器
_XRAY_DIR = str(settings.kb_root / "_meta" / "xray-companion")
if _XRAY_DIR not in sys.path:
    sys.path.insert(0, _XRAY_DIR)

try:
    from kb_engine import build_fts_query  # type: ignore
except Exception as exc:  # pragma: no cover
    logger.warning("未能导入 kb_engine.build_fts_query，将使用基础分词回退: %s", exc)
    build_fts_query = None


def _fallback_fts_query(query: str) -> str:
    tokens = [t.strip() for t in query.replace("？", " ").replace("?", " ").split() if len(t.strip()) >= 2]
    return " OR ".join(f'"{t}"' for t in tokens[:8])


def search_kb(query: str, *, top_k: int = 6) -> list[dict]:
    """Read-only search against kb_engine.db FTS5 index."""
    db_file = settings.kb_engine_db
    if not db_file.is_file():
        logger.warning("知识库索引库不存在: %s", db_file)
        return []

    fts_expr = build_fts_query(query) if build_fts_query else _fallback_fts_query(query)
    if not fts_expr:
        return []

    uri = f"file:{db_file.as_posix()}?mode=ro"
    results: list[dict] = []
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """
            SELECT atom_id, atom_type, feature_id, domain, bm25(atoms_fts) AS rank
            FROM atoms_fts
            WHERE atoms_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (fts_expr, top_k),
        ).fetchall()

        for row in rows:
            atom_id = row["atom_id"]
            atom_type = row["atom_type"]
            if atom_type == "rule":
                detail = conn.execute(
                    "SELECT title, condition_text, rule_text, calc_formula, source_path, start_line, end_line FROM atoms_rule WHERE atom_id = ?",
                    (atom_id,),
                ).fetchone()
                if detail:
                    results.append(
                        {
                            "type": "业务规则",
                            "domain": row["domain"],
                            "title": detail["title"],
                            "body": "\n".join(
                                p for p in (detail["condition_text"], detail["rule_text"], detail["calc_formula"]) if p
                            ),
                            "source": f"{detail['source_path']}#L{detail['start_line']}-L{detail['end_line']}",
                        }
                    )
            elif atom_type == "decision":
                detail = conn.execute(
                    "SELECT topic, version, before_design, after_design, source_path, start_line, end_line FROM atoms_decision WHERE atom_id = ?",
                    (atom_id,),
                ).fetchone()
                if detail:
                    results.append(
                        {
                            "type": "演进决策",
                            "domain": row["domain"],
                            "title": detail["topic"],
                            "body": f"版本:{detail['version']} | 变更前:{detail['before_design']} -> 变更后:{detail['after_design']}",
                            "source": f"{detail['source_path']}#L{detail['start_line']}-L{detail['end_line']}",
                        }
                    )
            elif atom_type == "pitfall":
                detail = conn.execute(
                    "SELECT cluster_name, symptom, trigger_cond, test_assertion, source_path, start_line, end_line FROM atoms_pitfall WHERE atom_id = ?",
                    (atom_id,),
                ).fetchone()
                if detail:
                    results.append(
                        {
                            "type": "防坑/客诉",
                            "domain": row["domain"],
                            "title": detail["cluster_name"] or detail["symptom"][:40],
                            "body": "\n".join(
                                p for p in (detail["symptom"], detail["trigger_cond"], detail["test_assertion"]) if p
                            ),
                            "source": f"{detail['source_path']}#L{detail['start_line']}-L{detail['end_line']}",
                        }
                    )
            elif atom_type == "contract":
                detail = conn.execute(
                    "SELECT contract_type, name, route, api_path, table_name, switch_key, source_path FROM atoms_contract WHERE atom_id = ?",
                    (atom_id,),
                ).fetchone()
                if detail:
                    results.append(
                        {
                            "type": f"契约({detail['contract_type']})",
                            "domain": row["domain"],
                            "title": detail["name"],
                            "body": " | ".join(
                                p for p in (detail["route"], detail["api_path"], detail["table_name"], detail["switch_key"]) if p
                            ),
                            "source": detail["source_path"],
                        }
                    )
        conn.close()
    except Exception as exc:
        logger.exception("检索 kb_engine.db 失败: %s", exc)
    return results


def answer_with_kb(question: str) -> str:
    hits = search_kb(question, top_k=6)
    if not settings.llm_api_key or not settings.llm_base_url or not settings.llm_model:
        if not hits:
            return "未在知识库中检索到直接匹配的内容，且尚未配置公司大模型 API（请在 .env 中配置 LLM_BASE_URL / LLM_API_KEY / LLM_MODEL）。"
        summary = "\n\n".join(
            f"【{h['type']}】{h['title']}\n{h['body'][:300]}\n出处：{h['source']}" for h in hits[:3]
        )
        return f"已检索到以下知识库条目（未配置大模型总结，直接展示命中片段）：\n\n{summary}"

    context_blocks = []
    for idx, h in enumerate(hits, start=1):
        context_blocks.append(
            f"[{idx}] ({h['type']} | {h['domain']}) {h['title']}\n内容：{h['body']}\n出处：{h['source']}"
        )
    context_text = "\n\n".join(context_blocks) if context_blocks else "（未检索到直接匹配的原子条目）"

    system_prompt = (
        "你是《智慧记业务架构》团队知识库助手。请严格依据提供的【知识库检索片段】回答用户问题：\n"
        "1. 回答要简洁、准确、条理清晰，适合在云之家群聊阅读；\n"
        "2. 必须在回答末尾列出引用的出处（如 `文档路径#L行号`）；\n"
        "3. 如果检索片段中没有足够依据，请明确说明“知识库当前未覆盖该细节”，禁止编造口径、接口名或配置项。"
    )
    user_prompt = f"用户问题：{question}\n\n【知识库检索片段】\n{context_text}"

    try:
        client = OpenAI(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            timeout=settings.llm_timeout,
        )
        resp = client.chat.completions.create(
            model=settings.llm_model,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            temperature=0.2,
        )
        answer = (resp.choices[0].message.content or "").strip()
        return answer or "大模型未返回有效内容，请稍后重试。"
    except Exception as exc:
        logger.exception("调用公司大模型接口失败: %s", exc)
        if hits:
            fallback = "\n".join(f"• {h['title']}（{h['source']}）" for h in hits[:3])
            return f"调用大模型接口异常（{exc}），为你列出最相关的知识库出处：\n{fallback}"
        return f"调用大模型接口异常：{exc}"
