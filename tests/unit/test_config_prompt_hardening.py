"""Blank environment variables, prompt path traversal and render-cache keys."""

import pytest

from backend import prompt_loader
from backend.config import Config
from backend.prompt_loader import load_prompt


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_env_vars_mean_unset(monkeypatch, blank):
    for name in ("MOCK_AGENTS", "BUDGET_LIMIT", "MAX_CLARIFYING_QUESTIONS"):
        monkeypatch.setenv(name, blank)
    cfg = Config.load()
    assert cfg.mock_agents is True  # blank must not select billable agents
    assert cfg.budget_limit == 200.0
    assert cfg.max_clarifying_questions == 6


def test_malformed_number_still_fails_loudly(monkeypatch):
    monkeypatch.setenv("BUDGET_LIMIT", "lots")
    with pytest.raises(ValueError):
        Config.load()


@pytest.fixture
def prompts(tmp_path, monkeypatch):
    """A prompts/ dir with one template, and a secret template outside it."""
    root = tmp_path / "prompts"
    (root / "v1").mkdir(parents=True)
    (root / "v1" / "show.jinja").write_text("{{ x }}", encoding="utf-8")
    (tmp_path / "secret.jinja").write_text("SECRET", encoding="utf-8")
    monkeypatch.setattr(prompt_loader, "PROMPTS_DIR", root)
    monkeypatch.setenv("DEBUG", "false")
    prompt_loader._clear_cache()
    yield tmp_path
    prompt_loader._clear_cache()


@pytest.mark.parametrize("version", ["..", "v1/../..", "v1\\..\\..", ".", "", "/"])
def test_version_cannot_escape_the_prompts_directory(prompts, version):
    with pytest.raises(ValueError, match="invalid prompt version"):
        load_prompt("secret", version=version)


def test_absolute_version_path_is_rejected(prompts):
    with pytest.raises(ValueError, match="invalid prompt version"):
        load_prompt("secret", version=str(prompts))


@pytest.mark.parametrize("name", ["../../secret", "../secret", "missing"])
def test_agent_name_cannot_escape_either(prompts, name):
    with pytest.raises(FileNotFoundError):
        load_prompt(name)


def test_equal_values_that_render_differently_do_not_share_a_cache_entry(prompts):
    values = [1, True, 1.0, [], {}, (), [1], (1,), [("a", 1)], {"a": 1}]
    assert [load_prompt("show", x=v) for v in values] == [str(v) for v in values]


def test_dict_order_and_mixed_key_types(prompts):
    assert load_prompt("show", x={"a": 1, "b": 2}) == "{'a': 1, 'b': 2}"
    assert load_prompt("show", x={"b": 2, "a": 1}) == "{'b': 2, 'a': 1}"
    assert load_prompt("show", x={1: "i", "s": 2}) == "{1: 'i', 's': 2}"


def test_unhashable_context_renders_uncached(prompts):
    assert load_prompt("show", x={"only"}) == "{'only'}"
    assert prompt_loader._RENDER_CACHE == {}


def test_repeat_render_is_served_from_the_cache(prompts):
    assert load_prompt("show", x=[1]) == "[1]"
    (prompts / "prompts" / "v1" / "show.jinja").unlink()
    assert load_prompt("show", x=[1]) == "[1]"
