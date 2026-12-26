# Copyright (c) 2025-2026, RTE (https://www.rte-france.com)
# This Source Code Form is subject to the terms of the Mozilla Public License, version 2.0.
# SPDX-License-Identifier: MPL-2.0
"""Several actions simulated in one run: the states ``simulate`` gives, within its
own tolerance, and the actions it could solve otherwise left to ``simulate``."""
from __future__ import annotations

import logging
import shutil
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("pypowsybl")

import pypowsybl as pp

from expert_op4grid_recommender import config, pipeline
from expert_op4grid_recommender.backends import Backend
from expert_op4grid_recommender.pypowsybl_backend import (
    ActionSpace,
    NetworkManager,
    PypowsyblObservation,
    grouped_simulation,
    grouped_simulations,
    simulate_together,
)

GRID = Path(__file__).parents[1] / "data" / "bare_env_small_grid_test"
CONTINGENCY = "P.SAOL31RONCI"
PHASE_SHIFTER = "GROSNY761"

#: Suggestions of every kind
EVERY_KIND = dict(
    N_PRIORITIZED_ACTIONS=20,
    MIN_LINE_RECONNECTIONS=2, MIN_LINE_DISCONNECTIONS=2, MIN_CLOSE_COUPLING=2, MIN_OPEN_COUPLING=2,
    MIN_LOAD_SHEDDING=2, MIN_RENEWABLE_CURTAILMENT=2, MIN_REDISPATCH=2,
)

#: ``simulate`` leaves up to 1 MW of imbalance: what it does to a loading here
SAME_RHO = 0.002

SAME = ("line_status", "line_or_bus", "line_ex_bus", "topo_vect", "load_p", "main_component_load_mw", "n_components")


@pytest.fixture(scope="module")
def context(tmp_path_factory):
    """The small test grid after its overflow graph, before the discovery. Its tap
    changers no longer regulate: a grid whose tap changers do is refused. One of
    its transformers can shift the phase, by 0 degree until told otherwise."""
    folder = tmp_path_factory.mktemp("grids") / "small_grid_test"
    shutil.copytree(GRID, folder)
    network = pp.network.load(str(folder / "grid.xiidm"))
    taps = list(network.get_ratio_tap_changers().index)
    network.update_ratio_tap_changers(id=taps, regulating=[False] * len(taps))
    steps = pd.Index([PHASE_SHIFTER] * 3, name="id")
    network.create_phase_tap_changers(
        pd.DataFrame({"regulation_mode": "CURRENT_LIMITER", "target_deadband": 2.0, "low_tap": 0, "tap": 1}, steps[:1]),
        pd.DataFrame({"r": 0.0, "x": 0.0, "g": 0.0, "b": 0.0, "rho": 1.0, "alpha": [-3.0, 0.0, 3.0]}, steps))
    (folder / "grid.xiidm").unlink()
    network.save(str(folder / "grid.xiidm"), format="XIIDM")

    saved = config.get_settings()
    try:
        config.override_settings(
            ENV_NAME=str(folder),
            FILE_ACTION_SPACE_DESC="reduced_model_actions_test_pypowsybl.json",
            DO_VISUALIZATION=False,
            **EVERY_KIND,
        )
        yield pipeline.run_analysis_step2_graph(pipeline.run_analysis_step1(
            analysis_date=None, current_timestep=0,
            current_lines_defaut=[CONTINGENCY], backend=Backend.PYPOWSYBL,
        ))
    finally:
        config.override_settings(saved)


@pytest.fixture(scope="module")
def start(context):
    """The N-1 state the actions start from."""
    return context.obs_simu_defaut


@pytest.fixture(scope="module")
def result(context):
    """The suggestions, each simulated on its own."""
    return pipeline.run_analysis_step2_discovery(context)


@pytest.fixture(scope="module")
def actions(start, result):
    """The suggestions, two of them at once, and a phase shifter moved by one tap."""
    actions = {action_id: card["action"] for action_id, card in result.prioritized_actions.items()}
    several = [next(action for action_id, action in actions.items() if action_id.startswith(kind))
               for kind in ("reco_", "redispatch_")]
    return {**actions, "both": several[0] + several[1],
            "pst": start._action_space({"pst_tap": {PHASE_SHIFTER: 2}})}


@pytest.fixture(scope="module")
def alone(start, actions):
    """The state after each of them, simulated on its own."""
    states = {}
    for action_id, action in actions.items():
        states[action_id], _, done, _ = start.simulate(action)
        assert not done, action_id
    return states


@pytest.fixture(scope="module")
def together(start, actions):
    return simulate_together(start, actions)


@pytest.fixture
def reasons(caplog):
    """Why actions were not simulated together."""
    caplog.set_level(logging.INFO, logger=grouped_simulation.__name__)
    return lambda: " / ".join(record.getMessage() for record in caplog.records)


def test_every_kind_of_action_is_simulated_in_the_run(start, actions, together):
    assert list(together) == list(actions)
    for kind in ("reco_", "disco_", "node_merging_", "curtail_", "load_shedding_", "redispatch_", "pst"):
        moves = [np.abs(state.p_or - start.p_or).max() for action_id, state in together.items()
                 if action_id.startswith(kind)]
        assert moves and max(moves) > 1.0, kind  # not vacuous


def test_the_states_are_those_of_simulate(alone, together):
    for action_id, state in together.items():
        expected = alone[action_id]
        np.testing.assert_allclose(state.rho, expected.rho, atol=SAME_RHO, err_msg=action_id)
        np.testing.assert_allclose(state.gen_p, expected.gen_p, atol=1.0, err_msg=action_id)
        for name in SAME:
            np.testing.assert_array_equal(getattr(state, name), getattr(expected, name), err_msg=f"{action_id}/{name}")


def test_they_are_closer_to_an_exact_load_flow(start, actions, together, monkeypatch):
    nm = start._network_manager
    exact = nm.ac_parameters(fast=True)
    exact.provider_parameters = {**exact.provider_parameters,
                                 "slackBusPMaxMismatch": "0.0001", "newtonRaphsonConvEpsPerEq": "1e-8"}
    monkeypatch.setattr(nm, "ac_parameters", lambda fast: exact)
    for action_id, action in actions.items():
        solved, _, done, _ = start.simulate(action)
        assert not done
        np.testing.assert_allclose(together[action_id].rho, solved.rho, atol=SAME_RHO / 20, err_msg=action_id)


def test_the_run_leaves_the_network_as_it_was(start, actions):
    nm = start._network_manager
    net = nm.network
    variants = net.get_variant_ids()

    def n_1():
        nm.set_working_variant(start._variant_id)
        try:
            return [net.get_lines(), net.get_switches(), net.get_loads(), net.get_generators(), net.get_buses()]
        finally:
            nm.reset_to_base()

    before = n_1()

    assert simulate_together(start, actions)

    assert net.get_variant_ids() == variants
    assert net.get_working_variant_id() == nm.base_variant_id
    for now, then in zip(n_1(), before):
        pd.testing.assert_frame_equal(now, then)


def test_a_diagram_reads_the_values_of_the_card(start, together):
    """The variant of an action is only solved for a diagram. Its load flow would
    stop within its tolerance of the state: it takes the values of the state."""
    nm = start._network_manager
    for state in list(together.values())[::4]:
        assert not state.has_variant
        card = state.solved_state()
        try:
            nm.set_working_variant(state._variant_id)
            drawn = PypowsyblObservation(nm, start._action_space, start._thermal_limits).solved_state()
        finally:
            nm.reset_to_base()
            nm.remove_variant(state._variant_id)
        assert list(drawn) == list(card)
        assert np.isnan(card.pop("_gen_q")).all()  # the run does not give it
        for name, value in card.items():
            if np.asarray(value).dtype.kind == "f":  # the network works the currents out again
                np.testing.assert_allclose(drawn[name], value, rtol=1e-9, atol=1e-6, err_msg=name)
            else:
                np.testing.assert_array_equal(drawn[name], value, err_msg=name)


def test_who_is_where_is_read_again_where_it_changes_only(start, actions, monkeypatch):
    """The table of the buses and that of the busbar sections, as the network gives
    them once each action is applied."""
    more_buses, gaps = [], []
    tables_after = grouped_simulation._Run._tables_after

    def compared(run, settings):
        tables, sections = tables_after(run, settings)
        buses = run.net.get_buses(attributes=["voltage_level_id"])
        gaps.extend([
            list(tables.buses.index) != list(buses.index),
            list(tables.buses["voltage_level_id"]) != list(buses["voltage_level_id"]),
            sections.to_dict() != run.net.get_busbar_sections(attributes=["bus_id"])["bus_id"].to_dict(),
        ])
        more_buses.append(len(buses) - len(run.before.buses))
        return tables, sections

    monkeypatch.setattr(grouped_simulation._Run, "_tables_after", compared)
    assert list(simulate_together(start, actions)) == list(actions)
    assert not any(gaps)
    assert min(more_buses) < 0  # nodes were merged: not vacuous


def test_an_action_without_an_effect_leaves_the_state_as_it_is(start, actions):
    lost_already = start._action_space({"set_line_status": [(CONTINGENCY, -1)]})
    states = simulate_together(start, {"nothing": lost_already, **dict(list(actions.items())[:1])})
    np.testing.assert_array_equal(states["nothing"].rho, start.rho)
    np.testing.assert_array_equal(states["nothing"].gen_p, start.gen_p)


# --- What is left to simulate -----------------------------------------------------


def _generator(start, holds_the_voltage: bool) -> str:
    """One that runs, and that a target of 0 MW stops."""
    gens = start._network_manager.network.get_generators(all_attributes=True)
    runs = (gens["target_p"] > 1.0) & (gens["min_p"] > 0) & gens["connected"]
    return gens.index[runs & (gens["voltage_regulator_on"] == holds_the_voltage)][0]


def _on_its_own(start, case: str):
    """An action the run does not simulate, or not as ``simulate`` does."""
    make, net = start._action_space, start._network_manager.network
    if case == "load":
        return make({"set_bus": {"loads_id": {net.get_loads().index[0]: -1}}})
    if case == "stopped":
        return make({"set_gen_p": {_generator(start, holds_the_voltage=True): 0.0}})
    # A line whose loss leaves voltage levels without a supply
    lines = start._network_manager.name_line[start.line_status]
    for line in lines:
        cut = make({"set_line_status": [(line, -1)]})
        if start.simulate(cut)[0].main_component_load_mw < start.main_component_load_mw:
            return cut
    raise AssertionError("no such line")


@pytest.mark.parametrize("case, reason", [
    ("load", "it connects or disconnects a load or a generator|unknown change"),
    ("stopped", "it starts or stops a generator that holds the voltage"),
    ("cut", "it leaves a branch in service without a flow|it cuts off a part of the grid"),
])
def test_an_action_is_left_on_its_own(start, actions, reasons, case, reason):
    others = dict(list(actions.items())[:2])
    states = simulate_together(start, {"alone": _on_its_own(start, case), **others})
    assert list(states) == list(others)
    assert any(part in reasons() for part in reason.split("|")), reasons()


def test_a_grid_whose_tap_changers_regulate_is_refused(reasons):
    nm = NetworkManager(network_path=GRID / "grid.xiidm")
    assert nm.regulates_in_steps
    start = _observed(nm)
    assert simulate_together(start, {"a": start._action_space({}), "b": start._action_space({})}) == {}
    assert "tap changers or shunts regulate" in reasons()


def _observed(nm):
    nm.create_variant("state")
    nm.set_working_variant("state")
    nm.run_load_flow()
    return PypowsyblObservation(nm, ActionSpace(nm), nm.get_thermal_limits(), variant_id="state")


def _in_dc(monkeypatch, start):
    monkeypatch.setattr(start._network_manager, "_default_dc", True)


def _without_a_variant(monkeypatch, start):
    monkeypatch.setattr(start, "_variant_id", None)


def _another_state(monkeypatch, start):
    monkeypatch.setattr(start, "_limit_or", np.asarray(start._limit_or) / 1e6)


def _no_line_out(monkeypatch, start):
    monkeypatch.setattr(start, "_line_status", np.ones_like(start._line_status))


def _failure(monkeypatch, start):
    def refuse():
        raise RuntimeError("no analysis")
    monkeypatch.setattr(grouped_simulation.security, "create_analysis", refuse)


@pytest.mark.parametrize("change, reason", [
    (_in_dc, "load flow in DC"),
    (_without_a_variant, "no network variant"),
    (_another_state, "does not find the N-1 state"),
    (_no_line_out, "no switch to open without an effect"),
    (_failure, "actions simulated one by one"),
])
def test_nothing_is_simulated_together_without_the_same_results(start, actions, reasons, monkeypatch, change, reason):
    nm = start._network_manager
    variants = nm.network.get_variant_ids()
    change(monkeypatch, start)

    assert simulate_together(start, actions) == {}

    assert reason in reasons()
    assert nm.network.get_variant_ids() == variants
    assert nm.network.get_working_variant_id() == nm.base_variant_id


# --- context["simulate_actions"] ----------------------------------------------------


def test_the_actions_come_back_in_order(start, actions):
    alone = []

    def simulate_here(action):
        alone.append(action)
        return "simulated here", {"exception": ["whatever"]}

    listed = [*list(actions.items())[:2], ("cut", _on_its_own(start, "cut")), *list(actions.items())[2:4]]
    states = list(grouped_simulations(listed, simulate_here, start, True))

    assert alone == [listed[2][1]]
    assert states[2] == ("simulated here", {"exception": ["whatever"]})
    for i in (0, 1, 3, 4):
        state, info = states[i]
        assert state._action is listed[i][1]
        assert info == {"exception": []}


def test_the_first_state_does_not_wait_for_the_others(start, actions, monkeypatch):
    built = []
    state_after = grouped_simulation._Run.state_after
    monkeypatch.setattr(grouped_simulation._Run, "state_after",
                        lambda run, action_id: built.append(action_id) or state_after(run, action_id))
    listed = list(actions.items())[:5]
    states = grouped_simulations(listed, None, start, True)
    next(states)
    assert built == [listed[0][0]]
    # The caller may read the network meanwhile
    nm = start._network_manager
    assert nm.network.get_working_variant_id() == nm.base_variant_id
    assert len(list(states)) == 4
    assert built == [action_id for action_id, _ in listed]


def test_a_few_actions_are_simulated_here(start, actions):
    """A run would take as long."""
    listed = list(actions.items())
    assert list(grouped_simulations(listed[:3], lambda action: "here", start, True)) == ["here"] * 3
    assert "here" not in list(grouped_simulations(listed[:4], lambda action: "here", start, True))


def test_the_discovery_gives_the_same_cards(context, result, reasons):
    context["simulate_actions"] = grouped_simulations
    try:
        cards = pipeline.run_analysis_step2_discovery(context).prioritized_actions
    finally:
        context["simulate_actions"] = None

    assert f"{len(cards)} of {len(cards)} action(s) simulated in one run" in reasons()
    assert list(cards) == list(result.prioritized_actions)
    for action_id, card in cards.items():
        alone = result.prioritized_actions[action_id]
        for name in ("max_rho_line", "is_rho_reduction", "description_unitaire"):
            assert card[name] == alone[name], (action_id, name)
        np.testing.assert_allclose(card["rho_after"], alone["rho_after"], atol=SAME_RHO, err_msg=action_id)
        assert card["max_rho"] == pytest.approx(alone["max_rho"], abs=SAME_RHO), action_id
