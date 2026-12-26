"""Edge cases for the registry, BudgetGuard and the clarifying PM's parser."""

import json
import os
from types import SimpleNamespace

import pytest
import yaml
from langchain_community.chat_models.fake import FakeListChatModel

from backend.agents import registry as registry_module
from backend.agents.budget_guard import BudgetAction, BudgetGuard
from backend.agents.clarifying_pm import ClarifyingPMAgent
from backend.agents.registry import AgentRegistry

AGENTS_YAML = """\
agents:
  café_agent:
    name: "Café Agent"
    role: "Rôle"
    description: "naïve"
    llm: { provider: openai, model: gpt-4o-mini }
other_section: { keep: "déjà vu" }
"""


@pytest.fixture
def agents_yaml(tmp_path):
    path = tmp_path / "agents.yaml"
    path.write_bytes(AGENTS_YAML.encode("utf-8"))
    return path


def _set_mtime(path, offset):
    stamp = os.path.getmtime(path) + offset
    os.utime(path, (stamp, stamp))


# --- registry ----------------------------------------------------------------


def test_registry_reads_and_persists_utf8(agents_yaml):
    """On Windows the locale encoding turned non-ASCII config into mojibake."""
    registry = AgentRegistry(config_path=str(agents_yaml))
    assert registry.get_config("café_agent").name == "Café Agent"

    registry.swap_agent("café_agent", "some.module", "SomeAgent", persist=True)

    saved = yaml.safe_load(agents_yaml.read_bytes().decode("utf-8"))
    assert saved["agents"]["café_agent"]["name"] == "Café Agent"
    assert saved["agents"]["café_agent"]["class_name"] == "SomeAgent"
    assert saved["other_section"] == {"keep": "déjà vu"}


def test_failed_persist_does_not_truncate_the_live_config(agents_yaml, monkeypatch):
    registry = AgentRegistry(config_path=str(agents_yaml))

    def fail(*_args, **_kwargs):
        raise yaml.YAMLError("cannot represent")

    monkeypatch.setattr(registry_module.yaml, "safe_dump", fail)
    with pytest.raises(yaml.YAMLError):
        registry.swap_agent("café_agent", "some.module", "SomeAgent", persist=True)
    assert agents_yaml.read_bytes() == AGENTS_YAML.encode("utf-8")


@pytest.mark.parametrize("text", ["", "- a\n", "agents:\n", "agents: []\n"])
def test_config_that_is_not_an_agent_mapping_is_rejected(tmp_path, text):
    path = tmp_path / "agents.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError, match="mapping"):
        AgentRegistry(config_path=str(path))


def test_hot_reload_keeps_the_old_config_while_the_file_is_truncated(agents_yaml):
    registry = AgentRegistry(config_path=str(agents_yaml))
    agents_yaml.write_bytes(b"")
    _set_mtime(agents_yaml, 10)
    assert registry._check_reload() is False
    assert registry.list_agents() == ["café_agent"]

    agents_yaml.write_bytes(AGENTS_YAML.replace("Café", "New").encode("utf-8"))
    _set_mtime(agents_yaml, 10)
    assert registry._check_reload() is True
    assert registry.get_config("café_agent").name == "New Agent"


def test_edit_during_a_load_is_picked_up_by_the_next_check(agents_yaml, monkeypatch):
    real_load = yaml.safe_load

    def load_then_edit(stream):
        data = real_load(stream)
        _set_mtime(agents_yaml, 10)
        return data

    with monkeypatch.context() as patch:
        patch.setattr(registry_module.yaml, "safe_load", load_then_edit)
        registry = AgentRegistry(config_path=str(agents_yaml))
    assert registry._check_reload() is True


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, True), ("", True), ("  ", True), (" TRUE ", True), ("false", False)],
)
def test_blank_mock_agents_does_not_enable_real_agents(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("MOCK_AGENTS", raising=False)
    else:
        monkeypatch.setenv("MOCK_AGENTS", value)
    assert registry_module._mock_agents_enabled() is expected


# --- BudgetGuard -------------------------------------------------------------


def _guard(tmp_path, monkeypatch, config):
    monkeypatch.chdir(tmp_path)  # BudgetGuard logs relative to the cwd
    path = tmp_path / "budget.yaml"
    path.write_text(config, encoding="utf-8")
    return BudgetGuard(config_path=str(path))


BUDGET_YAML = """\
budget:
  hard_limit: 100.0
  warning_levels:
    - { threshold: 0.50, action: log_only }
    - { threshold: 0.75, action: notify_user }
    - { threshold: 0.95, action: require_ack }
"""


@pytest.mark.parametrize("limit", ["0", "0.0", "-5"])
def test_can_spend_with_no_budget_refuses_instead_of_crashing(
    tmp_path, monkeypatch, limit
):
    guard = _guard(tmp_path, monkeypatch, f"budget: {{ hard_limit: {limit} }}\n")
    allowed, reason = guard.can_spend(1.0)
    assert allowed is False
    assert "exceed" in reason


@pytest.mark.parametrize("config", ["", "downgrade_paths:\n"])
def test_empty_budget_config_uses_defaults(tmp_path, monkeypatch, config):
    guard = _guard(tmp_path, monkeypatch, config)
    assert guard.state.hard_limit == 200.0
    assert guard.downgrade_model_for("gpt-4o") is None


@pytest.mark.parametrize("config", ["false\n", "0\n", "[]\n", '""\n', "- a\n"])
def test_budget_config_that_is_not_a_mapping_is_rejected(tmp_path, monkeypatch, config):
    """Falsy roots used to be read as an empty file, granting the $200 default."""
    with pytest.raises(ValueError, match="must be a mapping"):
        _guard(tmp_path, monkeypatch, config)


def test_raising_the_limit_rearms_the_thresholds(tmp_path, monkeypatch):
    guard = _guard(tmp_path, monkeypatch, BUDGET_YAML)
    assert guard.record_spend("a", 96.0) == BudgetAction.REQUIRE_ACK
    assert guard.approve_override("more", new_limit=200.0) is True

    assert guard.record_spend("a", 10.0) == BudgetAction.LOG_ONLY
    assert guard.record_spend("a", 86.0) == BudgetAction.REQUIRE_ACK


def test_lowering_the_limit_does_not_swallow_the_next_threshold(tmp_path, monkeypatch):
    guard = _guard(tmp_path, monkeypatch, BUDGET_YAML)
    assert guard.record_spend("a", 50.0) == BudgetAction.LOG_ONLY
    guard.approve_override("less", new_limit=60.0)
    assert guard.record_spend("a", 1.0) == BudgetAction.NOTIFY_USER


def test_override_without_a_new_limit_does_not_repeat_the_warning(
    tmp_path, monkeypatch
):
    guard = _guard(tmp_path, monkeypatch, BUDGET_YAML)
    guard.record_spend("a", 96.0)
    guard.approve_override("continue")
    assert guard.record_spend("a", 1.0) is None


# --- clarifying PM -----------------------------------------------------------


def _reply(**fields):
    return json.dumps({"next_question": None, "final_prd": None, "done": False, **fields})


async def _ask(*responses):
    agent = ClarifyingPMAgent(model=FakeListChatModel(responses=list(responses)))
    return await agent.execute({"idea": "todo", "questions": [], "answers": []})


@pytest.mark.parametrize("fence", ["```json\n{}\n```", "```\n{}\n```", "\n {} \n"])
async def test_clarifier_accepts_fenced_json(fence):
    # A second, unusable response proves the first one was parsed.
    out = await _ask(fence.replace("{}", _reply(next_question="Who?")), "garbage")
    assert out["artifact"] == {"question": "Who?"}


@pytest.mark.parametrize("blank", ["", "  \n"])
async def test_blank_prd_does_not_mask_the_question(blank):
    out = await _ask(_reply(next_question="Who?", final_prd=blank))
    assert out["artifact"] == {"question": "Who?"}


async def test_entirely_blank_response_is_an_error():
    out = await _ask(_reply(next_question="", final_prd=""))
    assert out["status"] == "error"


@pytest.mark.parametrize("content", [[{"type": "text", "text": "{}"}], None])
async def test_non_text_model_content_is_an_error_not_a_crash(content):
    class Model:
        async def ainvoke(self, messages):
            return SimpleNamespace(content=content)

    agent = ClarifyingPMAgent(model=Model())
    out = await agent.execute({"idea": "todo"})
    assert out == {
        "status": "error",
        "error": "invalid LLM response",
        "recoverable": True,
    }
