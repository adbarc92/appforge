"""Phase config coercions, and consistency of the shipped phases, prompts and briefs."""

import re
from pathlib import Path

import pytest
import yaml
from jinja2 import UndefinedError

from backend.engine.phases import PhasesConfig, load_downgrade_paths
from backend.engine.state_server import base_models_from_config
from backend.prompt_loader import _clear_cache, load_prompt

REPO_ROOT = Path(__file__).resolve().parents[2]
CFG = PhasesConfig.load(str(REPO_ROOT / "config" / "phases.yaml"))
BUDGET_YAML = str(REPO_ROOT / "config" / "budget.yaml")
AGENTS_YAML = str(REPO_ROOT / "config" / "agents.yaml")
PROMPTS = sorted(p.stem for p in (REPO_ROOT / "prompts" / "v1").glob("*.jinja"))

# What the real agents pass; every other template has a default for everything.
PLANNER_CONTEXT = {"prd": "THE-PRD", "rejection_comments": []}
CONTEXTS = {
    "clarifying_pm": {
        "idea": "THE-IDEA",
        "questions_so_far": [{"text": "Q1?"}],
        "answers_so_far": [{"text": "A1."}],
        "max_questions": 6,
    },
    "solution_architect": PLANNER_CONTEXT,
    "tech_lead": PLANNER_CONTEXT,
    "uiux_designer": PLANNER_CONTEXT,
}


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setenv("DEBUG", "false")
    _clear_cache()
    yield
    _clear_cache()


# --- phases.yaml coercions ---------------------------------------------------


def _load_phase(tmp_path, order="0", sim_cost="0"):
    path = tmp_path / "phases.yaml"
    path.write_text(
        f"phases:\n  - name: p\n    order: {order}\n"
        f"    agents: {{ a: {{ writes: w, sim_cost: {sim_cost} }} }}\n",
        encoding="utf-8",
    )
    return PhasesConfig.load(str(path))


@pytest.mark.parametrize("order", ["0.9", "-0.5", "no", "false", ".inf", ".nan"])
def test_order_is_not_coerced_to_an_integer(tmp_path, order):
    """int() reads 0.9 and `no` as 0, and raises OverflowError on .inf."""
    with pytest.raises(ValueError, match="p.order must be an integer"):
        _load_phase(tmp_path, order=order)


@pytest.mark.parametrize("order", ["0", "0.0", "'0'"])
def test_exact_integer_spellings_of_order_still_load(tmp_path, order):
    assert _load_phase(tmp_path, order=order).order_of("p") == 0


@pytest.mark.parametrize("cost", ["yes", "true", "false", "1" + "0" * 400])
def test_booleans_and_overflowing_costs_are_rejected(tmp_path, cost):
    with pytest.raises(ValueError, match="p.a.sim_cost must be a number"):
        _load_phase(tmp_path, sim_cost=cost)


# --- budget.yaml downgrade paths ---------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "- a\n",
        "downgrade_paths: [gpt-4o, gpt-4o-mini]\n",
        "downgrade_paths: gpt-4o\n",
        "downgrade_paths: { gpt-4o: }\n",
        "downgrade_paths: { gpt-4o: '' }\n",
        "downgrade_paths: { gpt-4o: 4.1 }\n",
        "downgrade_paths: { 4.1: gpt-4o }\n",
        "downgrade_paths: { gpt-4o: [gpt-4o-mini] }\n",
    ],
)
def test_malformed_downgrade_paths_fail_at_load(tmp_path, text):
    path = tmp_path / "budget.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="must be a"):
        load_downgrade_paths(str(path))


def test_shipped_downgrade_paths_terminate():
    paths = load_downgrade_paths(BUDGET_YAML)
    assert paths
    for model in paths:
        seen = [model]
        while seen[-1] in paths:
            seen.append(paths[seen[-1]])
            assert len(set(seen)) == len(seen), f"downgrade cycle: {seen}"


# --- shipped pipeline --------------------------------------------------------


def test_every_input_is_produced_before_it_is_read():
    """An input nobody has written yet is silently missing from the claim."""
    produced = {"idea"}
    for phase in CFG.phase_names:
        agents = CFG.agents_of(phase)
        for spec in agents.values():
            upstream, stack = set(), list(spec.depends_on)
            while stack:
                dep = stack.pop()
                upstream.add(agents[dep].writes)
                stack += agents[dep].depends_on
            missing = set(spec.reads) - produced - upstream
            assert not missing, f"{phase}.{spec.agent_id} reads {missing} too early"
        produced |= {spec.writes for spec in agents.values()}


def test_no_two_agents_write_the_same_key():
    writes = [s.writes for p in CFG.phase_names for s in CFG.agents_of(p).values()]
    assert len(set(writes)) == len(writes)


def test_every_phase_agent_has_a_model_and_a_prompt():
    models = base_models_from_config(AGENTS_YAML)
    for agent_id in CFG.all_agent_ids():
        assert models.get(agent_id), f"{agent_id} has no model"
        assert agent_id in PROMPTS, f"{agent_id} has no prompt"


def test_loading_the_config_is_repeatable():
    again = PhasesConfig.load(str(REPO_ROOT / "config" / "phases.yaml"))
    assert again.phase_names == CFG.phase_names
    assert again.all_agent_ids() == CFG.all_agent_ids()


def test_agents_of_returns_a_copy():
    CFG.agents_of("design").clear()
    assert "tech_lead" in CFG.agents_of("design")


# --- shipped prompts ---------------------------------------------------------


def test_every_configured_agent_has_a_prompt():
    agents = yaml.safe_load(Path(AGENTS_YAML).read_text(encoding="utf-8"))["agents"]
    assert PROMPTS == sorted(agents)


@pytest.mark.parametrize("name", PROMPTS)
def test_prompt_renders_completely_and_repeatably(name):
    context = CONTEXTS.get(name, {})
    first = load_prompt(name, **context)
    _clear_cache()
    assert load_prompt(name, **context) == first
    assert first.strip()
    assert "{%" not in first


@pytest.mark.parametrize("name", sorted(CONTEXTS))
def test_missing_required_context_fails_loudly(name):
    with pytest.raises(UndefinedError):
        load_prompt(name)


@pytest.mark.parametrize("name", ["solution_architect", "tech_lead", "uiux_designer"])
def test_rejection_comments_reach_the_planner(name):
    comments = ["FIRST-COMMENT", "SECOND-COMMENT"]
    rendered = load_prompt(name, prd="THE-PRD", rejection_comments=comments)
    assert "THE-PRD" in rendered
    assert rendered.index(comments[0]) < rendered.index(comments[1])
    assert comments[0] not in load_prompt(name, **PLANNER_CONTEXT)


@pytest.mark.parametrize(
    "idea", ["{{ 7 * 7 }}", "{% include 'tech_lead.jinja' %}", "<b>&</b>", "naïve ✓"]
)
def test_user_text_is_inserted_verbatim_not_evaluated(idea):
    context = {**CONTEXTS["clarifying_pm"], "idea": idea}
    assert idea in load_prompt("clarifying_pm", **context)


@pytest.mark.parametrize(
    "name",
    [
        "../../config/agents",
        "..\\..\\config\\agents",
        "/etc/passwd",
        "C:\\Windows\\win",
        "tech_lead\0",
        "",
    ],
)
def test_prompt_name_cannot_leave_the_version_directory(name):
    with pytest.raises(FileNotFoundError):
        load_prompt(name)


# --- phase briefs ------------------------------------------------------------


def test_phase_briefs_are_numbered_without_gaps():
    names = sorted(p.name for p in (REPO_ROOT / "phases").iterdir())
    assert names == [f"{n:02d}-brief.md" for n in range(15)]


@pytest.mark.parametrize("number", range(15))
def test_phase_brief_is_readable_and_titled(number):
    path = REPO_ROOT / "phases" / f"{number:02d}-brief.md"
    text = path.read_text(encoding="utf-8")  # raises if not UTF-8
    title = text.lstrip().splitlines()[0]
    assert re.search(rf"\bphase {number}\b", title, re.IGNORECASE)
