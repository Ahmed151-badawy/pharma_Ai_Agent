"""The reviewer (app/reviewer.py) and the two agents together (app/team.py)."""
import json
from datetime import date

import pytest
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import MemorySaver

from app.agent import run_turn, stream_turn
from app.reviewer import check_facts
from app.team import WITHHELD, build_team
from tests.fakes import ScriptedChatModel, say, tool_call

STOCK = "SELECT quantity_in_stock FROM batches WHERE batch_id = 'AMX-2026'"
APPROVE = tool_call("submit_review", {"verdict": "approve", "problems": []}, "review")


def revise(*problems):
    return tool_call("submit_review", {"verdict": "revise", "problems": list(problems)}, "review")


def make_team(assistant, reviewer):
    writes, checks = ScriptedChatModel(script=list(assistant)), ScriptedChatModel(script=list(reviewer))
    return build_team(llm=writes, reviewer_llm=checks, checkpointer=MemorySaver()), writes, checks


# ------------------------------------------------------------------ check 1: facts, without a model
EVIDENCE = ("Columns: ['batch_id', 'expiration_date', 'quantity_in_stock']\n"
            "Rows (1): [['AMX-2026', datetime.date(2027, 3, 29), 1250]]\n"
            "[fda_guidelines.txt] Store below 25°C (77°F). Limits simvastatin daily dose to a maximum of 20 mg.")


@pytest.mark.parametrize("draft", [
    "Batch AMX-2026 has 1250 units.",
    "Batch AMX\u20112026 has 1,250 units.",  # the hyphen models like to use
    "It expires on 2027-03-29.", "It expires on 29 March 2027.", "It expires on March 29th, 2027.", "It expires 29 Mar 2027.",
    "Store it below 25\u202f°C (77 °F).", "At most 20mg of simvastatin a day.",
    "I checked this today, 2026-12-29.", "I found nothing about that.",
])
def test_facts_from_the_evidence_pass(draft):
    assert check_facts(draft, EVIDENCE, today=date(2026, 12, 29)) == ([], [])


@pytest.mark.parametrize("draft, problem", [
    ("Batch AMX-2062 has 1250 units.", "Batch AMX-2062"),
    ("It expires on 29 March 2028.", "2028-03-29"),
    ("Store it below 30°C.", "30 °c"),
    ("At most 40 mg of simvastatin a day.", "40 mg"),
    ("At most 20 mcg of simvastatin a day.", "20 mcg"),  # right number, wrong unit
])
def test_invented_facts_are_certain_problems(draft, problem):
    problems, _ = check_facts(draft, EVIDENCE, today=date(2026, 12, 29))
    assert len(problems) == 1 and problem in problems[0]


def test_other_numbers_are_only_pointed_out():
    assert check_facts("There are 1300 units.", EVIDENCE) == ([], ["The number 1300 does not appear in the evidence as it is."])


def test_what_the_user_names_is_not_invented():
    assert check_facts("There is no batch XYZ-100.", "Rows (0): []", "Where is XYZ-100?") == ([], [])


# ------------------------------------------------------------------ the two agents together
def test_an_approved_answer_reaches_the_user(db):
    team, _, checks = make_team([tool_call("check_inventory_sql", {"query": STOCK}), say("Batch AMX-2026 has 15 units.")],
                                [APPROVE])
    result = run_turn(team, "alice", "session-1", "How much AMX-2026 do we have?")
    assert result.answer == "Batch AMX-2026 has 15 units."
    assert result.review == {"verdict": "approve", "problems": [], "checked_by": ["facts", "agent"], "revisions": 0}
    assert result.tools_used == ["check_inventory_sql"] and result.citations[0]["type"] == "sql"
    brief = checks.seen[0][-1].content  # the reviewer saw the question, the draft and the evidence
    assert "How much AMX-2026" in brief and "has 15 units" in brief and "quantity_in_stock" in brief


def test_an_invented_batch_is_sent_back_without_asking_the_model(db):
    team, writes, checks = make_team(
        [tool_call("check_inventory_sql", {"query": STOCK}), say("Batch AMX-9999 has 15 units."),
         tool_call("check_inventory_sql", {"query": STOCK}, "call_2"), say("Batch AMX-2026 has 15 units.")],
        [APPROVE])
    result = run_turn(team, "alice", "session-1", "How much amoxicillin do we have?")
    assert result.answer == "Batch AMX-2026 has 15 units."
    assert result.review["verdict"] == "approve" and result.review["revisions"] == 1
    assert len(checks.seen) == 1  # only the second draft needed the reviewer's model
    second_try = writes.seen[2]
    assert "Batch AMX-9999 is in no source" in second_try[0].content  # the reason is in the instructions
    assert not any("AMX-9999 has" in str(m.content) for m in second_try[1:])  # the draft is not in the conversation


def test_a_query_that_finds_nothing_proves_nothing(db):
    nothing = tool_call("check_inventory_sql", {"query": "SELECT quantity_in_stock FROM batches WHERE batch_id = 'AMX-9999'"})
    team, _, _ = make_team([nothing, say("Batch AMX-9999 has 15 units."), say("I found no such batch.")], [APPROVE])
    assert run_turn(team, "alice", "session-1", "How much amoxicillin?").answer == "I found no such batch."


def test_a_missing_warning_is_sent_back_by_the_reviewer(db, kb):
    team, _, _ = make_team(
        [tool_call("search_guidelines", {"query": "Ibuprofen warfarin"}), say("Yes, they can be taken together."),
         tool_call("search_guidelines", {"query": "Ibuprofen warfarin"}, "call_2"), say("No: the bleeding risk rises.")],
        [revise("The evidence warns of severe bleeding."), APPROVE])
    result = run_turn(team, "alice", "session-1", "Can ibuprofen be taken with warfarin?")
    assert result.answer == "No: the bleeding risk rises." and result.review["revisions"] == 1


def test_an_answer_that_stays_wrong_is_withheld_and_not_remembered(db):
    team, writes, _ = make_team(
        [say("Batch AMX-9999 has 15 units."), say("Batch AMX-9998 has 15 units."), say("Hello.")], [APPROVE])
    result = run_turn(team, "alice", "session-1", "How much amoxicillin do we have?")
    assert result.answer == WITHHELD
    assert result.review["verdict"] == "withheld" and "AMX-9998" in result.review["problems"][0]
    run_turn(team, "alice", "session-1", "Hi")
    remembered = " ".join(str(m.content) for m in writes.seen[2])
    assert "AMX-999" not in remembered.replace(writes.seen[2][0].content, "") and "rejected" not in writes.seen[2][0].content


def test_the_reviewer_can_look_things_up_itself(db, kb):
    team, _, checks = make_team([say("Amoxicillin is kept below 25°C.")],
                                [tool_call("search_guidelines", {"query": "Amoxicillin storage"}), APPROVE])
    result = run_turn(team, "alice", "session-1", "Is 25°C fine for amoxicillin?")
    assert result.review["verdict"] == "approve" and len(checks.seen) == 2
    assert result.tools_used == [] and result.citations == []  # its searches are not the assistant's sources


def test_without_a_reviewer_the_answer_says_so(db):
    team, _, _ = make_team([say("Hello, how can I help?")], [])  # an empty script fails like an outage
    result = run_turn(team, "alice", "session-1", "Hi")
    assert result.answer == "Hello, how can I help?"
    assert result.review["verdict"] == "not_reviewed" and result.review["checked_by"] == ["facts"]


def test_memory_and_a_fresh_review_for_every_turn(db):
    team, writes, checks = make_team(
        [tool_call("check_inventory_sql", {"query": STOCK}), say("AMX-2026 has 15 units."), say("Yes, AMX-2026 with 15 units.")],
        [APPROVE, APPROVE])
    run_turn(team, "alice", "session-1", "How much AMX-2026 do we have?")
    result = run_turn(team, "alice", "session-1", "Are you sure?")
    assert [m.content for m in writes.seen[2] if isinstance(m, HumanMessage)] == ["How much AMX-2026 do we have?", "Are you sure?"]
    assert result.review["revisions"] == 0 and result.tools_used == []
    assert "quantity_in_stock" in checks.seen[1][-1].content  # evidence of the earlier turn still counts


def test_nothing_of_a_rejected_draft_is_streamed(db):
    team, _, _ = make_team(
        [tool_call("check_inventory_sql", {"query": STOCK}), say("Batch AMX-9999 has 15 units."),
         tool_call("check_inventory_sql", {"query": STOCK}, "call_2"), say("Batch AMX-2026 has 15 units.")], [APPROVE])
    events = list(stream_turn(team, "alice", "session-1", "How much amoxicillin do we have?"))
    names = [e["event"] for e in events]
    assert names[0] == "session" and names[-2:] == ["citations", "done"]
    assert "AMX-9999" not in json.dumps([e for e in events if e["event"] == "token"])
    assert "".join(e["data"]["text"] for e in events if e["event"] == "token") == "Batch AMX-2026 has 15 units."
    assert events[-1]["data"] == {"tools_used": ["check_inventory_sql"], "answer": "Batch AMX-2026 has 15 units."}
    assert names.count("review") == 1 and names.index("review") < names.index("token")
    assert [e["data"]["name"] for e in events if e["event"] == "tool_call"] == ["check_inventory_sql"] * 2


def test_a_withheld_answer_is_streamed_as_such(db):
    team, _, _ = make_team([say("Batch AMX-9999 it is."), say("Batch AMX-9998 it is.")], [])
    events = list(stream_turn(team, "alice", "session-1", "Which batch?"))
    assert events[-1]["data"]["answer"] == WITHHELD
    assert next(e for e in events if e["event"] == "review")["data"]["verdict"] == "withheld"


def test_the_api_reports_the_review(client, viewer_headers, admin_headers):
    from app.main import app
    from app.routers.chat import agent_dependency

    team, _, _ = make_team([say("Hello.")], [APPROVE])
    app.dependency_overrides[agent_dependency] = lambda: team
    body = client.post("/api/v1/chat", headers=viewer_headers, json={"query": "Hi"}).json()
    assert body["review"]["verdict"] == "approve"
    entry = next(e for e in client.get("/api/v1/admin/audit", headers=admin_headers).json() if e["action"] == "chat")
    assert entry["detail"]["review"] == "approve"


def test_the_review_can_be_switched_off(settings, monkeypatch):
    from app import agent

    monkeypatch.setattr(agent, "build_llm", lambda: ScriptedChatModel(script=[AIMessage("x")]))
    for on, nodes in ((True, {"assistant", "reviewer"}), (False, {"agent", "tools"})):
        monkeypatch.setattr(settings, "review_answers", on)
        agent.get_agent.cache_clear()
        assert nodes <= set(agent.get_agent().get_graph().nodes)
    agent.get_agent.cache_clear()
