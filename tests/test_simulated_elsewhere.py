# Copyright (c) 2025-2026, RTE (https://www.rte-france.com)
# This Source Code Form is subject to the terms of the Mozilla Public License, version 2.0.
# SPDX-License-Identifier: MPL-2.0
"""Actions simulated in another process: they travel, their solved state comes
back, and the assessment reads it as if it had been solved here — to the last bit."""
from __future__ import annotations

import pickle

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("pypowsybl")

from expert_op4grid_recommender import config, pipeline
from expert_op4grid_recommender.backends import Backend
from expert_op4grid_recommender.pypowsybl_backend import NetworkManager, SolvedElsewhere

CONTINGENCY = "P.SAOL31RONCI"


def _sent(value):
    """``value`` as another process receives it."""
    return pickle.loads(pickle.dumps(value))


def _assert_same_state(a: dict, b: dict):
    assert list(a) == list(b)
    assert len(a) > 15  # not vacuous
    for name in a:
        x, y = np.asarray(a[name]), np.asarray(b[name])
        assert x.dtype == y.dtype, name
        assert np.array_equal(x, y, equal_nan=x.dtype.kind == "f"), name


def _n_1():
    """The N-1 state of the study, solved from its files."""
    return pipeline.run_analysis_step1(
        analysis_date=None, current_timestep=0,
        current_lines_defaut=[CONTINGENCY], backend=Backend.PYPOWSYBL,
    )


@pytest.fixture(scope="module")
def context():
    """The small test grid after its overflow graph, before the discovery."""
    saved = config.get_settings()
    try:
        config.override_settings(
            ENV_NAME="bare_env_small_grid_test",
            FILE_ACTION_SPACE_DESC="reduced_model_actions_test_pypowsybl.json",
            DO_VISUALIZATION=False,
        )
        yield pipeline.run_analysis_step2_graph(_n_1())
    finally:
        config.override_settings(saved)


@pytest.fixture(scope="module")
def here(context):
    """The N-1 observation of this process's network."""
    return context.obs_simu_defaut


@pytest.fixture(scope="module")
def start_elsewhere(here):
    """The one another process has, that loaded the same study."""
    obs = _n_1().obs_simu_defaut
    assert obs._network_manager is not here._network_manager
    return obs


@pytest.fixture(scope="module")
def result(context):
    return pipeline.run_analysis_step2_discovery(context)


def _one_of_each(env) -> dict:
    """An action of every kind the action space makes."""
    network = env.network_manager.network
    taps = network.get_phase_tap_changers()
    lines = network.get_lines(attributes=["connected1", "connected2"])
    line = lines.index[lines["connected1"] & lines["connected2"]][0]
    switch = sorted(network.get_switches().index)[0]
    load, generator = network.get_loads().index[0], network.get_generators().index[0]
    make = env.action_space
    actions = {
        "line status": make({"set_line_status": [(line, -1)]}),
        "buses": make({"set_bus": {"lines_or_id": {line: -1}, "lines_ex_id": {line: -1},
                                   "loads_id": {load: -1}}}),
        "switches": make({"switches": {switch: True}}),
        "power": make({"set_load_p": {load: 1.0}, "set_gen_p": {generator: 2.0}}),
    }
    if len(taps):
        actions["phase shifter"] = make({"pst_tap": {taps.index[0]: int(taps["low_tap"].iloc[0])}})
    actions["several"] = actions["line status"] + actions["power"]
    return actions


def _applied(nm: NetworkManager, action) -> list:
    """What an action changes on the network."""
    nm.create_variant("applied")
    nm.set_working_variant("applied")
    try:
        action.apply(nm)
        network = nm.network
        return [
            network.get_lines(attributes=["connected1", "connected2"]),
            network.get_switches(attributes=["open"]),
            network.get_loads(attributes=["connected", "p0"]),
            network.get_generators(attributes=["connected", "target_p"]),
            network.get_phase_tap_changers(attributes=["tap"]),
        ]
    finally:
        nm.reset_to_base()
        nm.remove_variant("applied")


def test_every_kind_of_action_can_be_sent(context):
    nm = context.obs_simu_defaut._network_manager
    untouched = _applied(nm, context.env.action_space({}))
    for kind, action in _one_of_each(context.env).items():
        expected = _applied(nm, action)
        assert not all(a.equals(b) for a, b in zip(expected, untouched)), kind  # not vacuous
        for a, b in zip(_applied(nm, _sent(action)), expected):
            pd.testing.assert_frame_equal(a, b)


def test_a_state_solved_elsewhere_reads_as_one_solved_here(here, start_elsewhere, result):
    assert len(result.prioritized_actions) >= 5  # not vacuous
    for card in result.prioritized_actions.values():
        elsewhere, _, _, info = start_elsewhere.simulate(_sent(card["action"]))
        state, info = _sent((elsewhere.solved_state(), info))

        obs = SolvedElsewhere(here, card["action"], state)

        assert not info["exception"]
        assert not obs.has_variant
        _assert_same_state(obs.solved_state(), card["observation"].solved_state())
        for name in ("rho", "line_status", "p_or", "a_or", "topo_vect", "load_p", "gen_p"):
            assert np.array_equal(getattr(obs, name), getattr(card["observation"], name)), name
        assert obs.main_component_load_mw == card["observation"].main_component_load_mw
        assert not obs.has_variant  # none of these reads needs it


def test_its_variant_is_solved_here_once_something_reads_it(here, result):
    nm = here._network_manager
    card = next(iter(result.prioritized_actions.values()))
    obs = SolvedElsewhere(here, card["action"], card["observation"].solved_state())
    nm.set_working_variant(here._variant_id)
    try:
        before = set(nm.network.get_variant_ids())

        variant = obs._variant_id

        assert obs.has_variant
        assert set(nm.network.get_variant_ids()) - before == {variant}
        assert obs._variant_id == variant
        assert nm.network.get_working_variant_id() == here._variant_id  # reading it moves nothing
        nm.set_working_variant(variant)
        solved_here = type(here)(nm, here._action_space, here._thermal_limits)
        _assert_same_state(solved_here.solved_state(), obs.solved_state())
    finally:
        nm.reset_to_base()
        nm.remove_variant(obs._variant_id)


def test_a_simulation_that_fails_travels_too(here):
    """An action the network refuses: its message arrives, and the state with it."""
    class Refused(type(here._action_space({}))):
        def apply(self, network_manager):
            raise ValueError("refused")

    obs, _, done, info = here.simulate(Refused())

    state, info = _sent((obs.solved_state(), info))

    assert done
    assert [str(e) for e in info["exception"]] == ["refused"]
    _assert_same_state(SolvedElsewhere(here, Refused(), state).solved_state(), obs.solved_state())


# --- context["simulate_actions"] -------------------------------------------------


@pytest.fixture
def simulate_actions(context):
    """Hands the simulations of the next discovery to a function."""
    def hand_over(simulate):
        context["simulate_actions"] = simulate
    yield hand_over
    context["simulate_actions"] = None


def _without_variants(cards) -> dict:
    return {action_id: {k: v for k, v in dict(card.items()).items() if k not in ("action", "observation")}
            for action_id, card in cards.items()}


def test_the_caller_simulates_the_actions(context, here, start_elsewhere, result, simulate_actions):
    calls = []

    def simulate(actions, simulate_here, start, fast_mode):
        calls.append(([action_id for action_id, _ in actions], start, fast_mode))
        for i, (_, action) in enumerate(actions):
            if i == 0:
                yield simulate_here(action)
                continue
            obs, _, _, info = start_elsewhere.simulate(action, fast_mode=fast_mode)
            yield SolvedElsewhere(start, action, obs.solved_state(), fast_mode), info

    simulate_actions(simulate)
    variants = set(here._network_manager.network.get_variant_ids())

    handed_over = pipeline.run_analysis_step2_discovery(context)

    assert calls == [(list(result.prioritized_actions), here, context.actual_fast_mode)]
    assert _without_variants(handed_over.prioritized_actions).keys() == result.prioritized_actions.keys()
    for action_id, card in _without_variants(handed_over.prioritized_actions).items():
        for name, value in _without_variants(result.prioritized_actions)[action_id].items():
            np.testing.assert_equal(card[name], value, err_msg=f"{action_id}/{name}")
    np.testing.assert_equal(handed_over.combined_actions, result.combined_actions)
    np.testing.assert_equal(handed_over.action_scores, result.action_scores)
    # Only the action simulated here has a variant on this network
    assert len(set(here._network_manager.network.get_variant_ids()) - variants) == 1


def test_a_missing_simulation_is_an_error(context, simulate_actions):
    """Better no result than cards beside the wrong action."""
    def simulate(actions, simulate_here, start, fast_mode):
        for _, action in actions[:-1]:
            yield simulate_here(action)

    simulate_actions(simulate)
    with pytest.raises(ValueError):
        pipeline.run_analysis_step2_discovery(context)


def test_the_caller_is_told_when_the_discovery_stops_early(context, simulate_actions):
    ended = []

    def simulate(actions, simulate_here, start, fast_mode):
        try:
            for _, action in actions:
                yield simulate_here(action)
        finally:
            ended.append(True)

    simulate_actions(simulate)
    steps = pipeline.iter_analysis_step2_discovery(context)
    next(steps)
    assert not ended
    steps.close()
    assert ended
