import json
import os
import sys
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from contextlib import AsyncExitStack, asynccontextmanager
from langchain_mcp_adapters.tools import load_mcp_tools
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_mcp_adapters.client import MultiServerMCPClient
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, StateGraph
from langgraph.types import interrupt

import config
from agent.prompts import ANALYST_SYSTEM_PROMPT, SCHEMA_LINKER_PROMPT
from agent.state import AgentState

def _extract_mcp_text(raw: Any) -> str:
    """将 langchain-mcp-adapters 返回的 str / 内容块 list 统一提取为字符串"""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts = []
        for item in raw:
            if isinstance(item, dict) and "text" in item:
                parts.append(str(item["text"]))
            else:
                parts.append(str(item))
        return "\n".join(parts)
    return json.dumps(raw, ensure_ascii=False)



def _build_llm(temperature: float = 0.0) -> ChatOpenAI:
    return ChatOpenAI(
        model=config.LLM_MODEL,
        api_key=config.OPENAI_API_KEY,
        base_url=config.OPENAI_BASE_URL,
        temperature=temperature,
        timeout=60,
        max_retries=5,
        extra_body={"enable_thinking": False},
    )

def _get_mcp_server_config(db_path: str | None = None) -> dict[str, Any]:
    env = os.environ.copy()
    env["DB_PATH"] = db_path or config.DB_PATH
    env["WORKSPACE_DIR"] = config.WORKSPACE_DIR
    env["SANDBOX_IMAGE"] = config.SANDBOX_IMAGE
    env["SANDBOX_TIMEOUT"] = str(config.SANDBOX_TIMEOUT)
    env["SANDBOX_MEM_LIMIT"] = config.SANDBOX_MEM_LIMIT

    base = Path(__file__).resolve().parent.parent
    return {
        "database": {
            "command": sys.executable,
            "args": [str(base / "mcp_servers" / "db_server.py")],
            "transport": "stdio",
            "env": env,
        },
        "sandbox": {
            "command": sys.executable,
            "args": [str(base / "mcp_servers" / "sandbox_server.py")],
            "transport": "stdio",
            "env": env,
        },
    }


@asynccontextmanager
async def create_agent_graph(
    db_path: str | None = None,
    enable_hitl: bool | None = None,
    max_retries: int | None = None,
    strict_sql_eval: bool = False,
    temperature: float = 0.0,
):
    """Async context manager yielding a compiled LangGraph app wired to MCP servers."""
    hitl_enabled = config.ENABLE_HITL if enable_hitl is None else enable_hitl
    retry_limit = config.MAX_RETRIES if max_retries is None else max_retries

    server_cfg = _get_mcp_server_config(db_path=db_path)
    mcp_client = MultiServerMCPClient(server_cfg)

    async with AsyncExitStack() as stack:
        tools = []
        for server_name in server_cfg:
            if strict_sql_eval and "python" in server_name.lower():
                continue
            session = await stack.enter_async_context(mcp_client.session(server_name))
            tools.extend(await load_mcp_tools(session))

        tool_map = {t.name: t for t in tools}

        llm = _build_llm(temperature=temperature)
        verifier_llm = _build_llm(temperature=0.0)
        allowed_tools = (
            {"execute_sql", "get_table_schema"}
            if strict_sql_eval
            else {"execute_sql", "run_python", "get_table_schema"}
        )
        agent_tools = [t for t in tools if t.name in allowed_tools]
        llm_with_tools = llm.bind_tools(agent_tools)

        async def schema_linker_node(state: AgentState) -> dict[str, Any]:
            raw_tables = await tool_map["list_tables"].ainvoke({})
            tables_data = json.loads(_extract_mcp_text(raw_tables))
            all_tables = tables_data.get("tables", [])

            if len(all_tables) <= 5:
                selected = all_tables
            else:
                resp = await verifier_llm.ainvoke(
                    [
                        SystemMessage(content=SCHEMA_LINKER_PROMPT),
                        HumanMessage(
                            content=f"Question: {state['query']}\nAvailable tables: {json.dumps(all_tables)}"
                        ),
                    ]
                )
                try:
                    parsed = json.loads(resp.content.strip().strip("`").replace("json\n", ""))
                    selected = [t for t in parsed.get("tables", []) if t in all_tables] or all_tables[:5]
                except Exception:
                    selected = all_tables[:5]

            schema_raw = await tool_map["get_table_schema"].ainvoke({"table_names": selected})
            return {
                "selected_tables": selected,
                "schema_context": _extract_mcp_text(schema_raw),
                "retry_count": 0,
                "max_retries": retry_limit,
                "generated_files": [],
            }

        eval_rules = (
            "\n\n[STRICT BENCHMARK MODE]\n"
            "- Output ONLY the exact column(s) explicitly requested by the question in your final SELECT clause.\n"
            "- NEVER include extra context columns (e.g., School Name, IDs, city/state) or ORDER BY metrics "
            "(e.g., COUNT, SUM, MAX, height, rate) in SELECT unless the question explicitly asks for both.\n"
            "- For date comparisons like 'after YYYY/M/D', use date(col) > 'YYYY-MM-DD' instead of comparing timestamps to '00:00:00'.\n"
            "- Beware of 1-to-many JOIN fan-out: use COUNT(DISTINCT ...) or subquery/CTE when aggregating across joined tables.\n"
            "- For 'most/least total in year YYYY', always GROUP BY the entity and ORDER BY SUM(...).\n"
            "- Match the exact row count requested: use LIMIT 1 for 'highest/lowest/most/which', "
            "LIMIT N for 'top/lowest N'; do NOT add LIMIT 1 to plural 'list all' questions.\n"
            "- Do NOT apply ROUND() unless the question explicitly requests rounding.\n"
            "- Your LAST execute_sql call MUST be a single, self-contained SQL query that returns the final answer.\n"
            "- Do NOT call run_python."
        ) if strict_sql_eval else ""

        async def planner_node(state: AgentState) -> dict[str, Any]:
            sys_content = (
                ANALYST_SYSTEM_PROMPT.format(schema_context=state.get("schema_context", ""))
                + eval_rules
            )
            sys_msg = SystemMessage(content=sys_content)
            history = list(state.get("messages", []))
            if not history:
                user_msg = HumanMessage(content=state["query"])
                messages = [sys_msg, user_msg]
                out_msgs: list[Any] = [user_msg]
            else:
                messages = [sys_msg] + history
                out_msgs = []

            response = await llm_with_tools.ainvoke(messages)
            out_msgs.append(response)
            out: dict[str, Any] = {"messages": out_msgs}
            if not response.tool_calls:
                out["final_answer"] = str(response.content)
            return out

        async def sql_verifier_node(state: AgentState) -> dict[str, Any]:
            """One-pass semantic SQL reviewer catching non-syntax traps before termination."""
            sql = state.get("last_sql") or ""
            verify_prompt = (
                "You are a strict SQLite semantic auditor for BIRD-SQL.\n"
                "Check the candidate SQL against the question for these 5 common bugs:\n"
                "1. Extra columns in SELECT not asked by the question (e.g., returning both name AND height/count when only one is asked).\n"
                "2. Timestamp comparison bug: using `col > 'YYYY-MM-DD 00:00:00'` instead of `date(col) > 'YYYY-MM-DD'` for 'after YYYY/M/D'.\n"
                "3. JOIN fan-out bug: counting/summing on a 1-to-many JOIN without DISTINCT or subquery deduplication.\n"
                "4. Missing GROUP BY + SUM() for 'least/most consumption/total in a year/period'.\n"
                "5. Ending on an exploratory query (e.g., `LIMIT 10` preview or checking column values instead of answering the question).\n\n"
                "If the SQL has NO clear bug among the 5 above, reply with exactly: PASS\n"
                "Otherwise, reply with: REVISE: <one concise sentence describing the exact fix needed>"
            )
            resp = await verifier_llm.ainvoke(
                [
                    SystemMessage(content=verify_prompt),
                    HumanMessage(content=f"Question: {state['query']}\nCandidate SQL:\n{sql}"),
                ]
            )
            verdict = str(resp.content).strip()
            if verdict.upper().startswith("REVISE"):
                feedback = HumanMessage(
                    content=(
                        f"[SQL VERIFIER] {verdict}\n"
                        "Please fix the SQL accordingly and call execute_sql once with the corrected final query."
                    )
                )
                return {
                    "messages": [feedback],
                    "retry_count": state.get("retry_count", 0) + 1,
                }
            return {}

        async def human_approval_node(state: AgentState) -> dict[str, Any]:
            last_msg = state["messages"][-1]
            if not isinstance(last_msg, AIMessage) or not last_msg.tool_calls:
                return {}

            needs_approval = any(tc["name"] == "run_python" for tc in last_msg.tool_calls)
            if not (hitl_enabled and needs_approval):
                return {}

            decision = interrupt(
                {
                    "type": "tool_approval",
                    "tool_calls": last_msg.tool_calls,
                    "message": "Approve Python code execution in Docker sandbox?",
                }
            )
            if not decision or not decision.get("approved", False):
                feedback = (
                    decision.get("feedback", "User rejected code execution.")
                    if isinstance(decision, dict)
                    else "Rejected."
                )
                reject_msgs = [
                    ToolMessage(
                        content=json.dumps({"error": f"Execution rejected by user: {feedback}"}),
                        tool_call_id=tc["id"],
                        name=tc["name"],
                    )
                    for tc in last_msg.tool_calls
                ]
                return {"messages": reject_msgs, "last_error": feedback}
            return {}

        async def tool_executor_node(state: AgentState) -> dict[str, Any]:
            last_msg = state["messages"][-1]
            if not isinstance(last_msg, AIMessage) or not last_msg.tool_calls:
                return {}

            tool_messages: list[ToolMessage] = []
            last_error = None
            last_sql = state.get("last_sql")
            retry_count = state.get("retry_count", 0)
            max_retry_allowed = state.get("max_retries", retry_limit)
            generated_files = list(state.get("generated_files", []))

            for tc in last_msg.tool_calls:
                name = tc["name"]
                args = tc["args"]
                if name == "execute_sql" and "sql" in args:
                    last_sql = args["sql"]

                if name not in tool_map:
                    result_str = json.dumps({"error": f"Unknown tool: {name}"})
                else:
                    try:
                        raw_res = await asyncio.wait_for(
                            tool_map[name].ainvoke(args),
                            timeout=25.0,
                        )
                        result_str = _extract_mcp_text(raw_res)
                    except asyncio.TimeoutError:
                        result_str = json.dumps(
                            {"error": f"Tool {name} timed out (>25s). Simplify the SQL query or avoid Cartesian joins."},
                            ensure_ascii=False,
                        )
                    except Exception as e:
                        result_str = json.dumps(
                            {"error": f"Tool {name} failed: {type(e).__name__}: {e}"},
                            ensure_ascii=False,
                        )

                try:
                    parsed = json.loads(result_str)
                    if isinstance(parsed, dict):
                        if "error" in parsed:
                            last_error = parsed["error"]
                            if max_retry_allowed > 0:
                                retry_count += 1
                        else:
                            last_error = None

                        if "generated_files" in parsed:
                            generated_files.extend(parsed["generated_files"])
                except Exception:
                    pass

                tool_messages.append(
                    ToolMessage(content=result_str, tool_call_id=tc["id"], name=name)
                )

            return {
                "messages": tool_messages,
                "last_sql": last_sql,
                "last_error": last_error,
                "retry_count": retry_count,
                "generated_files": sorted(set(generated_files)),
            }

        def route_after_planner(state: AgentState) -> str:
            last_msg = state["messages"][-1]
            if isinstance(last_msg, AIMessage) and last_msg.tool_calls:
                return "human_approval"

            already_verified = any(
                isinstance(m, HumanMessage) and str(m.content).startswith("[SQL VERIFIER]")
                for m in state.get("messages", [])
            )
            if (
                strict_sql_eval
                and state.get("max_retries", retry_limit) > 0
                and state.get("last_sql")
                and not state.get("last_error")
                and not already_verified
            ):
                return "sql_verifier"
            return END

        def route_after_verifier(state: AgentState) -> str:
            last_msg = state["messages"][-1]
            if isinstance(last_msg, HumanMessage) and str(last_msg.content).startswith("[SQL VERIFIER]"):
                return "planner"
            return END

        def route_after_tools(state: AgentState) -> str:
            max_retry_allowed = state.get("max_retries", retry_limit)
            if state.get("last_error") and (
                max_retry_allowed == 0 or state.get("retry_count", 0) > max_retry_allowed
            ):
                return END

            ai_tool_msgs = [
                m for m in state.get("messages", [])
                if isinstance(m, AIMessage) and m.tool_calls
            ]
            if len(ai_tool_msgs) >= 2:
                prev_calls = [
                    (tc["name"], json.dumps(tc.get("args", {}), sort_keys=True, ensure_ascii=False))
                    for tc in ai_tool_msgs[-2].tool_calls
                ]
                curr_calls = [
                    (tc["name"], json.dumps(tc.get("args", {}), sort_keys=True, ensure_ascii=False))
                    for tc in ai_tool_msgs[-1].tool_calls
                ]
                if prev_calls == curr_calls:
                    return END

            if len(ai_tool_msgs) >= 6:
                return END

            return "planner"

        builder = StateGraph(AgentState)
        builder.add_node("schema_linker", schema_linker_node)
        builder.add_node("planner", planner_node)
        builder.add_node("sql_verifier", sql_verifier_node)
        builder.add_node("human_approval", human_approval_node)
        builder.add_node("tool_executor", tool_executor_node)

        builder.set_entry_point("schema_linker")
        builder.add_edge("schema_linker", "planner")
        builder.add_conditional_edges(
            "planner",
            route_after_planner,
            {"human_approval": "human_approval", "sql_verifier": "sql_verifier", END: END},
        )
        builder.add_conditional_edges(
            "sql_verifier",
            route_after_verifier,
            {"planner": "planner", END: END},
        )
        builder.add_edge("human_approval", "tool_executor")
        builder.add_conditional_edges(
            "tool_executor",
            route_after_tools,
            {"planner": "planner", END: END},
        )

        checkpointer = await stack.enter_async_context(
            AsyncSqliteSaver.from_conn_string(config.CHECKPOINT_DB)
        )
        app = builder.compile(checkpointer=checkpointer)
        yield app
