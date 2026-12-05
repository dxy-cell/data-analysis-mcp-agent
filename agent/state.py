from typing import Annotated, Any, Optional, TypedDict
from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages


class AgentState(TypedDict, total=False):
    messages: Annotated[list[BaseMessage], add_messages]
    query: str
    selected_tables: list[str]
    schema_context: str
    last_sql: Optional[str]
    last_error: Optional[str]
    retry_count: int
    max_retries: int
    generated_files: list[str]
    final_answer: str
