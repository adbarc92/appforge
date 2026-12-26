"""Bridge a claimed task to an agent via the registry (mock/real).

No single execute() signature exists across agents: base MockAgent takes an
AgentTask and returns AgentResult; specialized/real agents take a dict and
return a dict. We always PASS a dict and read results defensively.
"""

from __future__ import annotations

from typing import Any


def _field(res: Any, name: str):
    """Read `name` from a dict-or-attribute result, else None."""
    if isinstance(res, dict):
        return res.get(name)
    return getattr(res, name, None)


def _raise_on_error(res: Any, agent_id: str) -> None:
    """Turn an agent's error *result* into an exception.

    Agents report failure by returning {"status": "error", ...}. The worker only
    retries on exceptions, so passing the result through would mark the task
    done and store the error dict as the phase's artifact.
    """
    if _field(res, "status") == "error":
        raise RuntimeError(
            f"{agent_id} failed: {_field(res, 'error') or 'unknown error'}"
        )


def _artifact(res: Any):
    art = _field(res, "artifact")
    return art if art is not None else res


def _writes_value(res: Any, writes_key: str):
    art = _artifact(res)
    if isinstance(art, dict):
        return art.get(writes_key, art)
    return art


async def _run_clarify_loop(task_input, registry, max_questions):
    clarifier = registry.get("clarifying_pm")
    po = registry.get("product_owner")
    idea = task_input.get("idea", "")
    # Dicts, not bare strings: clarifying_pm.jinja renders q.text / a.text under
    # StrictUndefined, so strings raise as soon as there is a prior question.
    questions: list[dict[str, Any]] = []
    answers: list[dict[str, Any]] = []
    for _ in range(max_questions + 1):
        res = await clarifier.execute(
            {
                "idea": idea,
                "questions": list(questions),
                "answers": list(answers),
                "mode": "autonomous",
            }
        )
        _raise_on_error(res, "clarifying_pm")
        art = _artifact(res)
        prd = None
        if isinstance(art, dict):
            prd = art.get("prd") or art.get("final_prd")
            question = art.get("question")
        else:
            question, prd = None, None
        if prd:
            return {"agent_id": "clarifying_pm", "output": prd}, {"prd": prd}
        if not question:
            break
        index = len(questions)
        questions.append({"text": question, "index": index})
        ans = await po.execute({"question": question})
        _raise_on_error(ans, "product_owner")
        ans_art = _artifact(ans)
        answers.append(
            {
                "question_index": index,
                "text": ans_art if isinstance(ans_art, str) else str(ans_art),
            }
        )
    # Fallback: synthesize a minimal PRD so the pipeline always advances in mock mode.
    prd = f"PRD for: {idea}"
    return {"agent_id": "clarifying_pm", "output": prd}, {"prd": prd}


async def run_agent_task(
    agent_id, phase, task_input, model, registry, cfg, max_questions=6
):
    if agent_id == "clarifying_pm":
        return await _run_clarify_loop(task_input, registry, max_questions)
    writes_key = cfg.agents_of(phase)[agent_id].writes
    agent = registry.get(agent_id)
    res = await agent.execute(
        dict(task_input, agent_id=agent_id, model=model, mode="autonomous")
    )
    _raise_on_error(res, agent_id)
    value = _writes_value(res, writes_key)
    return {"agent_id": agent_id, "output": value}, {writes_key: value}
