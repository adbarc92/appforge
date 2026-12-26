"""Malformed phase configs must fail at load time, not hang or misroute a run."""

import pytest

from backend.engine.phases import PhasesConfig, load_downgrade_paths


def _load(tmp_path, text):
    path = tmp_path / "phases.yaml"
    path.write_text(text, encoding="utf-8")
    return PhasesConfig.load(str(path))


def _one_phase(agents, extra=""):
    return f"phases:\n  - name: p\n    order: 0\n{extra}    agents:\n{agents}"


@pytest.mark.parametrize(
    "text",
    ["", "phases:\n", "phases: []\n", "phases: {}\n", "- not\n- a mapping\n", "{}\n"],
)
def test_config_without_phases_is_rejected(tmp_path, text):
    with pytest.raises(ValueError, match="non-empty 'phases' list"):
        _load(tmp_path, text)


@pytest.mark.parametrize("agents", ["", " {}", " []"])
def test_phase_without_agents_is_rejected(tmp_path, agents):
    text = f"phases:\n  - name: p\n    order: 0\n    agents:{agents}\n"
    with pytest.raises(ValueError, match="at least one agent"):
        _load(tmp_path, text)


@pytest.mark.parametrize("field", ["reads", "depends_on"])
@pytest.mark.parametrize("value", ["prd", "3", "[1]", "[null]", "{a: b}"])
def test_name_lists_must_be_lists_of_strings(tmp_path, field, value):
    agent = f"      a: {{ writes: out, {field}: {value} }}\n"
    with pytest.raises(ValueError, match=f"p.a.{field}"):
        _load(tmp_path, _one_phase(agent))


def test_null_and_missing_optional_fields_use_defaults(tmp_path):
    agents = (
        "      a: { writes: out, reads: null, depends_on: null, sim_cost: null }\n"
        "      b: { writes: out2 }\n"
    )
    cfg = _load(tmp_path, _one_phase(agents, extra="    gate: null\n"))
    assert cfg.gate_of("p") == "none"
    for spec in cfg.agents_of("p").values():
        assert (spec.reads, spec.depends_on, spec.sim_cost) == ([], [], 0.0)


@pytest.mark.parametrize("cost", ["-1", ".nan", ".inf", "cheap", "[1]"])
def test_invalid_sim_cost_is_rejected(tmp_path, cost):
    with pytest.raises(ValueError, match="sim_cost"):
        _load(
            tmp_path, _one_phase(f"      a: {{ writes: out, sim_cost: {cost} }}\n")
        )


@pytest.mark.parametrize("agent", ["{ reads: [] }", "{ writes: '' }", "{ writes: 1 }"])
def test_writes_is_required(tmp_path, agent):
    with pytest.raises(ValueError, match="p.a.writes"):
        _load(tmp_path, _one_phase(f"      a: {agent}\n"))


@pytest.mark.parametrize("gate", ["no", "1", "''"])
def test_gate_must_be_a_name(tmp_path, gate):
    """YAML parses a bare `no` as False, which used to count as a real gate."""
    with pytest.raises(ValueError, match="p.gate"):
        _load(
            tmp_path,
            _one_phase("      a: { writes: out }\n", extra=f"    gate: {gate}\n"),
        )


@pytest.mark.parametrize(
    "agents",
    [
        "      a: { writes: x, depends_on: [b] }\n"
        "      b: { writes: y, depends_on: [a] }\n",
        "      a: { writes: x, depends_on: [c] }\n"
        "      b: { writes: y, depends_on: [a] }\n"
        "      c: { writes: z, depends_on: [b] }\n"
        "      ok: { writes: w }\n",
    ],
)
def test_dependency_cycles_are_rejected(tmp_path, agents):
    with pytest.raises(ValueError, match="dependency cycle"):
        _load(tmp_path, _one_phase(agents))


def test_diamond_dependencies_are_not_a_cycle(tmp_path):
    agents = (
        "      top: { writes: t }\n"
        "      l: { writes: l, depends_on: [top] }\n"
        "      r: { writes: r, depends_on: [top] }\n"
        "      end: { writes: e, depends_on: [l, r] }\n"
    )
    cfg = _load(tmp_path, _one_phase(agents))
    assert cfg.agents_of("p")["end"].depends_on == ["l", "r"]


@pytest.mark.parametrize(
    ("deps", "message"), [("[a]", "depends on itself"), ("[zz]", "unknown intra-phase")]
)
def test_self_and_unknown_dependencies_are_rejected(tmp_path, deps, message):
    agent = f"      a: {{ writes: out, depends_on: {deps} }}\n"
    with pytest.raises(ValueError, match=message):
        _load(tmp_path, _one_phase(agent))


def test_duplicate_agent_ids_are_rejected_not_silently_dropped(tmp_path):
    agents = "      a: { writes: first }\n      a: { writes: second }\n"
    with pytest.raises(ValueError, match="duplicate key 'a' on line 6"):
        _load(tmp_path, _one_phase(agents))


def test_yaml_merge_keys_still_work(tmp_path):
    text = (
        "base: &base\n"
        "  reads: [prd]\n"
        "  sim_cost: 0.5\n"
        "phases:\n"
        "  - name: p\n"
        "    order: 0\n"
        "    agents:\n"
        "      a:\n"
        "        <<: *base\n"
        "        writes: out\n"
    )
    spec = _load(tmp_path, text).agents_of("p")["a"]
    assert (spec.reads, spec.sim_cost, spec.writes) == (["prd"], 0.5, "out")


def _named_phases(*pairs):
    return "phases:\n" + "".join(
        f"  - name: {name}\n    order: {order}\n    agents: {{ a: {{ writes: w }} }}\n"
        for name, order in pairs
    )


def test_duplicate_phase_names_are_rejected(tmp_path):
    with pytest.raises(ValueError, match="unique"):
        _load(tmp_path, _named_phases(("p", 0), ("p", 1)))


@pytest.mark.parametrize("orders", [(0, 0), (1, 2), (0, 2), (-1, 0)])
def test_non_contiguous_orders_are_rejected(tmp_path, orders):
    with pytest.raises(ValueError, match="0..N-1"):
        _load(tmp_path, _named_phases(("p", orders[0]), ("q", orders[1])))


@pytest.mark.parametrize("order", ["first", "null", "[]"])
def test_non_integer_order_is_rejected(tmp_path, order):
    with pytest.raises(ValueError, match="p.order"):
        _load(tmp_path, _named_phases(("p", order)))


def test_phases_are_sorted_by_order_not_file_position(tmp_path):
    cfg = _load(tmp_path, _named_phases(("late", 1), ("early", 0)))
    assert cfg.phase_names == ["early", "late"]


def test_blank_env_override_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("APPFORGE_PHASES", "")
    assert "clarify" in PhasesConfig.load().phase_names


@pytest.mark.parametrize("text", ["", "downgrade_paths:\n", "budget: {}\n"])
def test_missing_downgrade_paths_mean_no_downgrades(tmp_path, text):
    path = tmp_path / "budget.yaml"
    path.write_text(text, encoding="utf-8")
    assert load_downgrade_paths(str(path)) == {}
