"""Two agents, one answer: the assistant writes a draft, the reviewer checks it.

    begin -> assistant -> reviewer --approve--> end
                 ^            |
                 +--revise----+   (MAX_REVISIONS times; after that the draft is withheld)

A rejected draft is taken out of the conversation, so it is neither shown nor remembered.
"""
import logging
from typing import Annotated, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, RemoveMessage, ToolMessage
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

from app.agent import AssistantState, as_text, build_assistant
from app.reviewer import build_reviewer, review

logger = logging.getLogger(__name__)
MAX_REVISIONS = 1
WITHHELD = ("I could not confirm my answer with the inventory or the documents, so I am not giving it to you. "
            "Please check the sources below, or ask again in a different way.")


class TeamState(TypedDict):
    messages: Annotated[list[AnyMessage], add_messages]
    feedback: str
    revisions: int
    review: dict


def _begin(_: TeamState) -> dict:
    return {"feedback": "", "revisions": 0, "review": {}}


def _evidence(messages: list[AnyMessage]) -> str:
    """What the tools returned in this conversation. Follow-up questions build on what earlier turns looked up."""
    parts = []
    for m in messages:
        if not isinstance(m, ToolMessage):
            continue
        # A result often leaves out what the query asked for by name. A query that found nothing proves nothing, though.
        queries = [c["query"] for c in (m.artifact or {}).get("citations", []) if c["type"] == "sql" and c["row_count"]]
        parts.append(f"[{m.name}] {' '.join(queries)}\n{as_text(m.content)}")
    return "\n\n".join(parts)


def _review_node(reviewer):
    def node(state: TeamState) -> dict:
        messages = state["messages"]
        asked = max((i for i, m in enumerate(messages) if m.type == "human"), default=0)
        draft = messages[-1]
        result = review(reviewer, as_text(messages[asked].content), as_text(draft.content), _evidence(messages))
        found = result.as_dict() | {"revisions": state["revisions"]}
        if result.verdict != "revise":
            return {"feedback": "", "review": found}
        logger.warning("Draft rejected by the reviewer: %s", result.problems)
        if state["revisions"] < MAX_REVISIONS:
            return {"messages": [RemoveMessage(id=draft.id)], "feedback": " ".join(result.problems),
                    "revisions": state["revisions"] + 1, "review": found}
        return {"messages": [RemoveMessage(id=draft.id), AIMessage(WITHHELD)], "feedback": "",
                "review": found | {"verdict": "withheld"}}

    return node


def build_team(llm, reviewer_llm=None, checkpointer=None):
    graph = StateGraph(TeamState)
    graph.add_node("begin", _begin)
    graph.add_node("assistant", build_assistant(llm, state_schema=AssistantState))
    graph.add_node("reviewer", _review_node(build_reviewer(reviewer_llm or llm)))
    graph.add_edge(START, "begin")
    graph.add_edge("begin", "assistant")
    graph.add_edge("assistant", "reviewer")
    graph.add_conditional_edges("reviewer", lambda state: "assistant" if state["feedback"] else END, ["assistant", END])
    return graph.compile(checkpointer=checkpointer or MemorySaver())
