# Copyright (c) 2025-2026, RTE (https://www.rte-france.com)
# This Source Code Form is subject to the terms of the Mozilla Public License, version 2.0.
# SPDX-License-Identifier: MPL-2.0
"""The assessment of the actions reads less from pypowsybl, and hands each
action over once simulated. Neither may change a result: every comparison here
is exact, to the last bit."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("pypowsybl")

from expert_op4grid_recommender import config, pipeline
from expert_op4grid_recommender.backends import Backend
from expert_op4grid_recommender.pypowsybl_backend.observation import PypowsyblObservation
from expert_op4grid_recommender.utils import reassessment
from expert_op4grid_recommender.utils.reassessment import AssessedAction, FoundActions

CONTINGENCY = "P.SAOL31RONCI"


class _FullReads:
    """A network whose tables are read whole, then cut to the columns asked
    for: what the observation did before it asked for them only."""

    def __init__(self, network):
        self._network = network

    def __getattr__(self, name):
        read = getattr(self._network, name)
        if not name.startswith("get_"):
            return read

        def full(*args, attributes=None, **kwargs):
            table = read(*args, **kwargs)
            return table if attributes is None else table[attributes]
        return full


def _state(obs) -> dict:
    """Every number, text and array of an observation."""
    return {k: v for k, v in vars(obs).items()
            if isinstance(v, (np.ndarray, pd.Series, int, float, str))}


def _assert_same(a, b, path=""):
    """``a`` and ``b`` are identical, NaN at the same places included."""
    if isinstance(a, dict):
        assert list(a) == list(b), path
        for key in a:
            _assert_same(a[key], b[key], f"{path}/{key}")
    elif isinstance(a, (list, tuple)):
        assert len(a) == len(b), path
        for i, (x, y) in enumerate(zip(a, b)):
            _assert_same(x, y, f"{path}[{i}]")
    elif isinstance(a, (np.ndarray, pd.Series)):
        x, y = np.asarray(a), np.asarray(b)
        assert x.dtype == y.dtype, path
        assert np.array_equal(x, y, equal_nan=x.dtype.kind == "f"), path
    elif isinstance(a, (float, np.floating)):
        assert a == b or (np.isnan(a) and np.isnan(b)), path
    else:
        assert a == b, path


@pytest.fixture(scope="module")
def step2_context():
    """The small test grid after its overflow graph, before the discovery."""
    saved = config.get_settings()
    try:
        config.override_settings(
            ENV_NAME="bare_env_small_grid_test",
            FILE_ACTION_SPACE_DESC="reduced_model_actions_test_pypowsybl.json",
            DO_VISUALIZATION=False,
        )
        context = pipeline.run_analysis_step1(
            analysis_date=None, current_timestep=0,
            current_lines_defaut=[CONTINGENCY], backend=Backend.PYPOWSYBL,
        )
        yield pipeline.run_analysis_step2_graph(context)
    finally:
        config.override_settings(saved)


@pytest.fixture(scope="module")
def result(step2_context):
    return pipeline.run_analysis_step2_discovery(step2_context)


def test_an_observation_reads_the_same_from_narrow_tables(result, step2_context):
    """Same solved states — N-1 and each action's, node splits and
    disconnections included —, tables read whole then narrow."""
    nm = step2_context.obs_simu_defaut._network_manager
    states = [step2_context.obs_simu_defaut] + [
        card["observation"] for card in result.prioritized_actions.values()]
    assert len(states) > 5  # not vacuous
    network = nm.network
    for obs in states:
        nm.set_working_variant(obs._variant_id)
        try:
            narrow = PypowsyblObservation(nm, obs._action_space, obs._thermal_limits)
            nm.network = _FullReads(network)
            full = PypowsyblObservation(nm, obs._action_space, obs._thermal_limits)
        finally:
            nm.network = network
            nm.set_working_variant(nm.base_variant_id)
        assert len(_state(full)) > 15  # not vacuous
        _assert_same(_state(narrow), _state(full))


def test_the_topology_of_the_grid_is_that_of_its_substations(result, step2_context):
    """Read in one go, for a solved state and for an action not applied yet."""
    start, cards = step2_context.obs_simu_defaut, result.prioritized_actions.values()
    seen = set()
    for obs in [start, *(card["observation"] for card in cards), *(start + card["action"] for card in cards)]:
        by_substation = np.concatenate([obs.sub_topology(sub) for sub in range(obs.n_sub)])
        _assert_same(obs.topo_vect, by_substation)
        seen.add(by_substation.tobytes())
    assert len(seen) > 5  # not vacuous


def test_each_position_of_the_topology_names_its_element(step2_context):
    obs = step2_context.obs_simu_defaut
    nm = obs._network_manager
    elements = [
        element for sub in range(obs.n_sub) for element in (
            *({"type": "load", "load_id": i} for i in nm._loads_per_sub[sub]),
            *({"type": "gen", "gen_id": i} for i in nm._gens_per_sub[sub]),
            *({"line_id": True, "line_or_id": i} for i in nm._lines_or_per_sub[sub]),
            *({"line_id": True, "line_ex_id": i} for i in nm._lines_ex_per_sub[sub]))]
    assert [obs.topo_vect_element(position) for position in range(len(obs.topo_vect))] == elements


def test_the_reactive_power_at_both_ends_is_the_network_s(step2_context):
    obs = step2_context.obs_simu_defaut
    nm = obs._network_manager
    nm.set_working_variant(obs._variant_id)
    try:
        flows = pd.concat([nm.network.get_lines(), nm.network.get_2_windings_transformers()])
    finally:
        nm.set_working_variant(nm.base_variant_id)
    flows = flows.reindex(nm.name_line).fillna(0.0)
    _assert_same(obs.q_or, flows["q1"].values)
    _assert_same(obs.q_ex, flows["q2"].values)
    assert np.abs(obs.q_or).max() > 1.0  # not vacuous
    obs.q_or[:] = 0.0  # the caller's own copy
    assert np.abs(obs.q_or).max() > 1.0


def test_only_the_state_the_actions_start_from_keeps_its_tables(result, step2_context):
    """They take 4 MB on a European grid."""
    assert step2_context.obs_simu_defaut._read is not None
    assert [card["observation"]._read for card in result.prioritized_actions.values()] == [None] * len(
        result.prioritized_actions)


def test_what_is_read_once_is_the_same_in_every_variant(result, step2_context):
    nm = step2_context.obs_simu_defaut._network_manager
    for card in result.prioritized_actions.values():
        nm.set_working_variant(card["observation"]._variant_id)
        try:
            ends = pd.concat([nm.network.get_lines(), nm.network.get_2_windings_transformers()])
            switches = nm.network.get_switches()
        finally:
            nm.set_working_variant(nm.base_variant_id)
        ends = ends.reindex(nm.name_line)
        for cached, column in zip(nm.line_voltage_levels, ("voltage_level1_id", "voltage_level2_id")):
            assert list(cached) == list(ends[column])
        assert nm.switch_ids == set(switches.index)


def test_the_switches_are_listed_once_for_all_actions(step2_context, monkeypatch):
    nm = step2_context.obs_simu_defaut._network_manager
    monkeypatch.setattr(nm, "_cached_switch_ids", None)
    reads = []
    real = nm.network.get_switches

    class _Counting:
        def __getattr__(self, name):
            return getattr(network, name)

        def get_switches(self, *args, **kwargs):
            reads.append(kwargs)
            return real(*args, **kwargs)

    network = nm.network
    switch = sorted(nm.network.get_switches().index)[0]
    monkeypatch.setattr(nm, "network", _Counting())
    nm.create_variant("once")
    nm.set_working_variant("once")
    try:
        for is_open in (True, False, True):
            step2_context.env.action_space({"switches": {switch: is_open}}).apply(nm)
        assert bool(real().loc[switch, "open"]) is True
    finally:
        nm.set_working_variant(nm.base_variant_id)
        nm.remove_variant("once")
    assert reads == [{"attributes": []}]


def _card(card) -> dict:
    """A card's content; its observation by value, without its variant's name
    (each simulation takes a new one)."""
    content = {k: v for k, v in dict(card.items()).items() if k not in ("action", "observation")}
    state = _state(card["observation"])
    state.pop("_variant_id")
    return {**content, "observation": state}


def test_step_by_step_the_discovery_is_the_same(result, step2_context):
    nm = step2_context.obs_simu_defaut._network_manager
    steps = pipeline.iter_analysis_step2_discovery(step2_context)
    seen = []
    while True:
        try:
            step = next(steps)
        except StopIteration as end:
            streamed = end.value
            break
        assert isinstance(step, AssessedAction)
        # The caller may read the network between two actions
        assert nm.network.get_working_variant_id() == nm.base_variant_id
        seen.append(step)

    total = len(result.prioritized_actions)
    assert total >= 5  # not vacuous
    assert [s.action_id for s in seen] == list(result.prioritized_actions)
    assert [(s.done, s.total) for s in seen] == [(i + 1, total) for i in range(total)]
    assert all(streamed.prioritized_actions[s.action_id] is s.card for s in seen)

    for action_id, card in result.prioritized_actions.items():
        _assert_same(_card(streamed.prioritized_actions[action_id]), _card(card), action_id)
    assert streamed.action_scores == result.action_scores
    assert streamed.pre_existing_overloads == result.pre_existing_overloads
    assert streamed.structural_antennas == result.structural_antennas
    assert list(streamed.combined_actions) == list(result.combined_actions)
    assert streamed.assessment_time > 0


def test_the_actions_found_are_announced_before_their_assessment(result, step2_context, monkeypatch):
    assessed = []
    assess = reassessment.iter_reassess_prioritized_actions
    monkeypatch.setattr(reassessment, "iter_reassess_prioritized_actions",
                        lambda actions, context: assessed.append(list(actions)) or assess(actions, context))
    steps = pipeline.iter_analysis_step2_discovery(step2_context, announce=True)
    found = next(steps)
    assert isinstance(found, FoundActions)
    assert list(found.actions) == list(result.prioritized_actions)
    assert not assessed

    first = next(steps)
    assert isinstance(first, AssessedAction)
    assert first.action_id == next(iter(found.actions))
    assert first.card["action"] is found.actions[first.action_id]
    assert assessed == [list(found.actions)]
    steps.close()


def test_the_time_between_two_actions_is_not_assessment(step2_context, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(pipeline.time, "time", lambda: now[0])
    for _ in (steps := pipeline.iter_analysis_step2_discovery(step2_context)):
        now[0] += 100.0  # what the caller does with the action
    assert steps.gi_frame is None

    steps = pipeline.iter_analysis_step2_discovery(step2_context)
    try:
        while True:
            next(steps)
            now[0] += 100.0
    except StopIteration as end:
        assert end.value.assessment_time == 0.0
