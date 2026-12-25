# Copyright (c) 2025-2026, RTE (https://www.rte-france.com)
# This Source Code Form is subject to the terms of the Mozilla Public License, version 2.0.
# SPDX-License-Identifier: MPL-2.0
"""A transformer with both ends on one node carries the current of its loop.

OpenLoadFlow gives it no flow, so closing the coupler beside a phase shifter
showed it at 0 % when it was short-circuited, often beyond its limit.

The network: voltage level ``A`` has two buses joined by ``COUPLER`` (open) and by
the transformer ``T``; ``G`` holds the voltage of the first one. The lines ``L1``
(A1-B), ``L2`` (A2-B), ``L3`` (A1-C) and ``L4`` (C-B) feed the load of ``B``. The
expected flows come from the load flow itself, on the same network with a line of
nearly no impedance in place of the coupler: ``T`` then has its ends on two nodes.
"""
import numpy as np
import pandas as pd
import pytest

pp = pytest.importorskip("pypowsybl")

from expert_op4grid_recommender.pypowsybl_backend import (  # noqa: E402
    ActionSpace,
    NetworkManager,
    PypowsyblObservation,
)
from expert_op4grid_recommender.pypowsybl_backend.loop_flows import complete_loop_flows  # noqa: E402
from expert_op4grid_recommender.pypowsybl_backend.overflow_analysis import OverflowSimulator  # noqa: E402
from expert_op4grid_recommender.utils.superposition import (  # noqa: E402
    compute_combined_pair_superposition,
)

FLOWS = ["p1", "q1", "i1", "p2", "q2", "i2"]
MERGE = {"switches": {"COUPLER": False}}
LIMIT = 1000.0


def _network(alpha=-6.0, rated_u2=400.0, x=5.0, r=0.05, coupler="open"):
    n = pp.network.create_empty()
    n.create_substations(id=["SA", "SB", "SC"])
    n.create_voltage_levels(id=["A", "B", "C"], substation_id=["SA", "SB", "SC"],
                            topology_kind=["BUS_BREAKER"] * 3, nominal_v=[400.0] * 3)
    n.create_buses(id=["A1", "A2", "B1", "C1"], voltage_level_id=["A", "A", "B", "C"])
    lines = [("L1", "A", "A1", "B", "B1", 0.4, 12.0), ("L2", "A", "A2", "B", "B1", 0.4, 14.0),
             ("L3", "A", "A1", "C", "C1", 0.5, 10.0), ("L4", "C", "C1", "B", "B1", 0.5, 11.0)]
    if coupler == "short line":
        lines.append(("SHORT", "A", "A1", "A", "A2", 0.0, 1e-3))
    else:
        n.create_switches(id="COUPLER", voltage_level_id="A", bus1_id="A1", bus2_id="A2",
                          kind="BREAKER", open=coupler == "open")
    n.create_lines(pd.DataFrame.from_records(index="id", data=[
        dict(id=line, voltage_level1_id=vl1, bus1_id=bus1, voltage_level2_id=vl2, bus2_id=bus2,
             r=r_line, x=x_line, g1=0.0, b1=1e-5, g2=0.0, b2=1e-5)
        for line, vl1, bus1, vl2, bus2, r_line, x_line in lines]))
    n.create_2_windings_transformers(
        id="T", voltage_level1_id="A", bus1_id="A1", voltage_level2_id="A", bus2_id="A2",
        rated_u1=400.0, rated_u2=rated_u2, r=r, x=x, g=1e-6, b=-2e-5)
    n.create_phase_tap_changers(
        pd.DataFrame.from_records(index="id", data=[
            dict(id="T", tap=0, low_tap=0, regulation_mode="CURRENT_LIMITER", target_deadband=0.0)]),
        pd.DataFrame.from_records(index="id", data=[
            dict(id="T", r=0.0, x=20.0, g=0.0, b=0.0, rho=1.0, alpha=alpha)]))
    n.create_operational_limits(pd.DataFrame.from_records(index="element_id", data=[
        dict(element_id="T", side=side, name="permanent_limit", type="CURRENT", value=LIMIT,
             acceptable_duration=-1) for side in ("ONE", "TWO")]))
    n.create_generators(id="G", voltage_level_id="A", bus_id="A1", target_p=600.0, min_p=0.0,
                        max_p=2000.0, target_v=400.0, voltage_regulator_on=True)
    n.create_loads(id="D", voltage_level_id="B", bus_id="B1", p0=600.0, q0=50.0)
    return n


def _solved(dc=False, **network):
    nm = NetworkManager(network=_network(**network))
    nm._default_dc = dc
    assert nm.run_load_flow().status.name == "CONVERGED"
    return nm


def _flows(nm, columns=FLOWS):
    return nm.network.get_2_windings_transformers(attributes=columns).loc["T"].to_numpy(dtype=float)


def _observed(nm):
    """The observation of the state, and how to simulate an action from it."""
    action_space = ActionSpace(nm)
    obs = PypowsyblObservation(nm, action_space)
    return obs, lambda action: obs.simulate(action_space(action), keep_variant=True)[0]


@pytest.mark.parametrize("alpha, rated_u2", [
    (-6.0, 400.0), (6.0, 400.0),  # a phase shifter, either way
    (0.0, 404.0),                 # a ratio only
    (3.0, 396.0),
])
@pytest.mark.parametrize("dc", [False, True])
def test_the_loop_flow_is_the_one_the_load_flow_gives_on_two_nodes(alpha, rated_u2, dc):
    case = dict(alpha=alpha, rated_u2=rated_u2, dc=dc)
    columns = ["p1", "p2"] if dc else FLOWS

    got = _flows(_solved(coupler="closed", **case), columns)

    expected = _flows(_solved(coupler="short line", **case), columns)
    np.testing.assert_allclose(got, expected, rtol=1e-3, atol=0.2)
    if not dc:
        assert abs(got[2]) > 300  # A


def test_no_other_result_moves():
    network = _network(coupler="closed")
    pp.loadflow.run_ac(network)
    tables = (network.get_lines, network.get_buses, network.get_generators, network.get_loads)
    before = [table() for table in tables]

    assert complete_loop_flows(network) == ["T"]

    for table, expected in zip(tables, before):
        pd.testing.assert_frame_equal(table(), expected, check_exact=True)


def test_a_state_solved_again_gets_its_loop_flow_again():
    nm = _solved(coupler="closed")
    current = _flows(nm, ["i1"])

    nm.network.update_generators(id="G", target_v=380.0)
    nm.run_load_flow()

    np.testing.assert_allclose(_flows(nm, ["i1"]), current * 380 / 400, rtol=1e-3)


def test_nothing_is_written_when_the_transformer_joins_two_nodes(monkeypatch):
    nm = _solved(coupler="open")
    monkeypatch.setattr(nm.network, "update_2_windings_transformers",
                        lambda *args, **kwargs: pytest.fail("written"))

    assert complete_loop_flows(nm.network) == []


@pytest.mark.parametrize("network, generator", [
    ({"x": 0.0, "r": 0.0}, "supplied"),  # nothing would limit the current
    ({}, "not supplied"),
])
def test_a_loop_without_a_finite_current_is_left_without_flow(network, generator):
    n = _network(coupler="closed", **network)
    if generator == "not supplied":
        n.update_lines(id=["L1", "L2", "L3"], connected1=[False] * 3)
        n.update_generators(id="G", connected=False)
    pp.loadflow.run_ac(n)

    assert complete_loop_flows(n) == []
    assert np.isnan(n.get_2_windings_transformers().loc["T", "p1"])


def test_closing_the_coupler_of_a_phase_shifter_loads_it():
    obs, simulate = _observed(_solved(coupler="open"))
    phase_shifter = list(obs.name_line).index("T")

    merged = simulate(MERGE)

    # 400 kV shifted by 6 degrees over 6 ohms: about 4 000 A
    assert merged.rho[phase_shifter] == pytest.approx(4.03, abs=0.02)
    assert merged.rho[phase_shifter] > 3 * obs.rho[phase_shifter] > 0


def test_a_pair_with_the_coupler_is_exact_in_dc():
    nm = _solved(coupler="open", dc=True)
    obs, simulate = _observed(nm)
    line, coupled = list(nm.name_line).index("L2"), list(nm.name_sub).index("A")
    open_line = {"set_line_status": [("L2", -1)]}

    pair = compute_combined_pair_superposition(
        obs, simulate(MERGE), simulate(open_line), [], [coupled], [line], [])

    assert "error" not in pair, pair.get("error")
    np.testing.assert_allclose(pair["p_or_combined"], simulate({**MERGE, **open_line}).p_or, atol=1e-6)


def test_a_dc_cut_leaves_the_loop_flow_of_an_ac_state():
    """The overflow graph would show a change the cut does not make."""
    nm = _solved(coupler="closed")
    obs, _ = _observed(nm)
    phase_shifter = list(obs.name_line).index("T")

    cut = OverflowSimulator(nm, obs, use_dc=True).solve_cut(["L1"])

    assert cut.converged
    assert cut.p1[phase_shifter] == pytest.approx(obs.p_or[phase_shifter], abs=1e-6)
    assert abs(obs.p_or[phase_shifter]) > 1000  # MW
