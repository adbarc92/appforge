"""The adapter against failing agents and the real (LLM-backed) clarifying PM."""

import json

import pytest
from langchain_community.chat_models.fake import FakeListChatModel

from backend.agents.base_agent import AgentResult
from backend.agents.clarifying_pm import ClarifyingPMAgent
from backend.engine.agent_adapter import run_agent_task
from backend.engine.phases import PhasesConfig

CFG = PhasesConfig.load("config/phases.yaml")


class _Agent:
    """Returns its scripted results in order, recording each task it was given."""

    def __init__(self, *results):
        self.results = list(results)
        self.tasks = []

    async def execute(self, task):
        self.tasks.append(task)
        return self.results.pop(0)


class _Registry:
    def __init__(self, **agents):
        self.agents = agents

    def get(self, agent_id):
        return self.agents[agent_id]


async def _clarify(registry, **kw):
    return await run_agent_task(
        "clarifying_pm", "clarify", {"idea": "todo app"}, "m", registry, CFG, **kw
    )


@pytest.mark.parametrize(
    "error_result",
    [
        {"status": "error", "error": "invalid LLM response", "recoverable": True},
        AgentResult(status="error", error="invalid LLM response"),
    ],
)
async def test_agent_error_result_raises_instead_of_becoming_the_artifact(error_result):
    registry = _Registry(tech_lead=_Agent(error_result))
    with pytest.raises(RuntimeError, match="tech_lead failed: invalid LLM response"):
        await run_agent_task("tech_lead", "design", {"prd": "x"}, "m", registry, CFG)


async def test_error_result_without_a_message_still_raises():
    registry = _Registry(tech_lead=_Agent({"status": "error"}))
    with pytest.raises(RuntimeError, match="unknown error"):
        await run_agent_task("tech_lead", "design", {}, "m", registry, CFG)


async def test_clarifier_error_does_not_fabricate_a_prd():
    registry = _Registry(
        clarifying_pm=_Agent({"status": "error", "error": "synthesis failed"}),
        product_owner=_Agent(),
    )
    with pytest.raises(RuntimeError, match="synthesis failed"):
        await _clarify(registry)


async def test_product_owner_error_is_not_used_as_an_answer():
    registry = _Registry(
        clarifying_pm=_Agent({"status": "success", "artifact": {"question": "Who?"}}),
        product_owner=_Agent(AgentResult(status="error", error="po down")),
    )
    with pytest.raises(RuntimeError, match="product_owner failed: po down"):
        await _clarify(registry)


async def test_real_clarifying_pm_survives_a_follow_up_turn():
    """Turn two renders the prior Q&A; bare strings raised UndefinedError there."""
    replies = [
        {"next_question": "Who is it for?", "final_prd": None, "done": False},
        {"next_question": None, "final_prd": "# Real PRD", "done": True},
    ]
    model = FakeListChatModel(responses=[json.dumps(r) for r in replies])
    registry = _Registry(
        clarifying_pm=ClarifyingPMAgent(model=model),
        product_owner=_Agent(AgentResult(status="success", artifact="Engineers")),
    )
    _, writes = await _clarify(registry)
    assert writes == {"prd": "# Real PRD"}


async def test_clarify_loop_accumulates_indexed_questions_and_answers():
    clarifier = _Agent(
        {"status": "success", "artifact": {"question": "Q0"}},
        {"status": "success", "artifact": {"question": "Q1"}},
        {"status": "success", "artifact": {"prd": "# PRD"}},
    )
    po = _Agent(
        AgentResult(status="success", artifact="A0"),
        AgentResult(status="success", artifact={"text": "A1"}),
    )
    await _clarify(_Registry(clarifying_pm=clarifier, product_owner=po))

    assert clarifier.tasks[0]["questions"] == [] and clarifier.tasks[0]["answers"] == []
    assert clarifier.tasks[2]["questions"] == [
        {"text": "Q0", "index": 0},
        {"text": "Q1", "index": 1},
    ]
    assert clarifier.tasks[2]["answers"] == [
        {"question_index": 0, "text": "A0"},
        {"question_index": 1, "text": "{'text': 'A1'}"},
    ]
    assert [t["question"] for t in po.tasks] == ["Q0", "Q1"]


async def test_clarify_loop_is_bounded_when_the_agent_never_finishes():
    question = {"status": "success", "artifact": {"question": "Again?"}}
    clarifier = _Agent(*[question] * 10)
    po = _Agent(*[AgentResult(status="success", artifact="yes")] * 10)
    _, writes = await _clarify(
        _Registry(clarifying_pm=clarifier, product_owner=po), max_questions=2
    )
    assert len(clarifier.tasks) == 3
    assert writes == {"prd": "PRD for: todo app"}
