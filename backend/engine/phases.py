"""Loader/validator for config/phases.yaml — the six-phase source of truth."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

import yaml


@dataclass(frozen=True)
class AgentSpec:
    agent_id: str
    reads: list[str]
    writes: str
    sim_cost: float
    depends_on: list[str]


@dataclass(frozen=True)
class PhaseSpec:
    name: str
    order: int
    gate: str
    agents: dict[str, AgentSpec]


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys.

    PyYAML silently keeps the last duplicate, so listing an agent id twice in a
    phase would drop the first agent from the pipeline without a word.
    """

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            if (
                not isinstance(key_node, yaml.ScalarNode)
                or key_node.tag == "tag:yaml.org,2002:merge"  # `<<: *anchor`
            ):
                continue
            key = self.construct_object(key_node)
            if key in seen:
                raise ValueError(
                    f"duplicate key {key!r} on line {key_node.start_mark.line + 1}"
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _str_list(value: Any, where: str) -> list[str]:
    """Validate an optional list of names.

    A bare string must be rejected, not iterated: list("prd") is ['p','r','d'].
    """
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValueError(f"{where} must be a list of names, got {value!r}")
    return list(value)


def _name(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{where} must be a non-empty string, got {value!r}")
    return value


def as_mapping(value: Any, where: str) -> dict:
    """Validate an optional YAML mapping; a missing or blank one is empty."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{where} must be a mapping, got {value!r}")
    return value


def _order(value: Any, where: str) -> int:
    # int() alone would read a YAML `no` as 0 and truncate 0.9 to 0.
    try:
        order = None if isinstance(value, bool) else int(value)
    except (TypeError, ValueError, OverflowError):
        order = None
    if order is None or (isinstance(value, float) and order != value):
        raise ValueError(f"{where} must be an integer, got {value!r}")
    return order


def _sim_cost(value: Any, where: str) -> float:
    if isinstance(value, bool):  # float(True) is 1.0
        raise ValueError(f"{where} must be a number, got {value!r}")
    try:
        cost = 0.0 if value is None else float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"{where} must be a number, got {value!r}") from exc
    if not math.isfinite(cost) or cost < 0:
        raise ValueError(f"{where} must be finite and >= 0, got {value!r}")
    return cost


def _parse_agent(agent_id: Any, raw: Any, phase: str) -> AgentSpec:
    where = f"{phase}.{agent_id}"
    _name(agent_id, f"{phase} agent id")
    if not isinstance(raw, dict):
        raise ValueError(f"{where} must be a mapping, got {raw!r}")
    return AgentSpec(
        agent_id=agent_id,
        reads=_str_list(raw.get("reads"), f"{where}.reads"),
        writes=_name(raw.get("writes"), f"{where}.writes"),
        sim_cost=_sim_cost(raw.get("sim_cost"), f"{where}.sim_cost"),
        depends_on=_str_list(raw.get("depends_on"), f"{where}.depends_on"),
    )


def _parse_phase(raw: Any) -> PhaseSpec:
    if not isinstance(raw, dict):
        raise ValueError(f"each phase must be a mapping, got {raw!r}")
    name = _name(raw.get("name"), "phase name")
    order = _order(raw.get("order"), f"{name}.order")
    # YAML reads a bare `no`/`off` as False, which would otherwise count as a gate.
    gate = raw.get("gate")
    gate = "none" if gate is None else _name(gate, f"{name}.gate")
    agents = raw.get("agents")
    if not isinstance(agents, dict) or not agents:
        # A phase with no tasks can never complete, so the run would hang there.
        raise ValueError(f"{name} must define at least one agent")
    return PhaseSpec(
        name=name,
        order=order,
        gate=gate,
        agents={aid: _parse_agent(aid, a, name) for aid, a in agents.items()},
    )


class PhasesConfig:
    def __init__(self, phases: list[PhaseSpec]):
        self._phases = sorted(phases, key=lambda p: p.order)
        self._by_name = {p.name: p for p in self._phases}

    @classmethod
    def load(cls, path: str | None = None) -> PhasesConfig:
        path = path or os.getenv("APPFORGE_PHASES") or "config/phases.yaml"
        text = Path(path).read_text(encoding="utf-8")
        raw = yaml.load(text, Loader=_UniqueKeyLoader)  # a SafeLoader subclass
        phases = raw.get("phases") if isinstance(raw, dict) else None
        if not isinstance(phases, list) or not phases:
            raise ValueError(f"{path} must define a non-empty 'phases' list")
        cfg = cls([_parse_phase(p) for p in phases])
        cfg._validate()
        return cfg

    def _validate(self) -> None:
        orders = [p.order for p in self._phases]
        if orders != list(range(len(self._phases))):
            raise ValueError(f"phase orders must be 0..N-1, got {orders}")
        if len(self._by_name) != len(self._phases):
            raise ValueError(f"phase names must be unique, got {self.phase_names}")
        for p in self._phases:
            for aid, spec in p.agents.items():
                for dep in spec.depends_on:
                    if dep == aid:
                        raise ValueError(f"{p.name}.{aid} depends on itself")
                    if dep not in p.agents:
                        raise ValueError(
                            f"{p.name}.{aid} depends on unknown intra-phase agent {dep!r}"
                        )
            # Agents in a cycle never become ready, which would hang the run.
            try:
                TopologicalSorter(
                    {aid: spec.depends_on for aid, spec in p.agents.items()}
                ).prepare()
            except CycleError as exc:
                raise ValueError(
                    f"{p.name} has a dependency cycle: {' -> '.join(exc.args[1])}"
                ) from exc

    @property
    def phase_names(self) -> list[str]:
        return [p.name for p in self._phases]

    def order_of(self, name: str) -> int:
        return self._by_name[name].order

    def gate_of(self, name: str) -> str:
        return self._by_name[name].gate

    def agents_of(self, name: str) -> dict[str, AgentSpec]:
        return dict(self._by_name[name].agents)

    def all_agent_ids(self) -> list[str]:
        return [aid for p in self._phases for aid in p.agents]


def load_downgrade_paths(path: str = "config/budget.yaml") -> dict[str, str]:
    raw = as_mapping(yaml.safe_load(Path(path).read_text(encoding="utf-8")), path)
    where = f"{path} downgrade_paths"
    paths = as_mapping(raw.get("downgrade_paths"), where)
    # Unvalidated, a bad entry only surfaces once a run has spent 85% of its
    # budget, as a crash in every worker's claim.
    for model, cheaper in paths.items():
        _name(model, f"{where} key")
        _name(cheaper, f"{where}.{model}")
    return paths
