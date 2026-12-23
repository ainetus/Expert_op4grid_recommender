# Copyright (c) 2025-2026, RTE (https://www.rte-france.com)
# See AUTHORS.txt
# This Source Code Form is subject to the terms of the Mozilla Public License, version 2.0.
# SPDX-License-Identifier: MPL-2.0
"""One load flow for the state after the cut of the overloads (pypowsybl backend).

Step 2 first checks that cutting the overloads leaves a grid that converges and
loses no load, then builds the overflow graph of that same cut. The check hands
its solved state over (``SolvedCut``); any other state is solved again.
"""
import numpy as np
import pandas as pd
import pytest

pypowsybl = pytest.importorskip("pypowsybl")

from expert_op4grid_recommender.backends import Backend, make_backend  # noqa: E402
from expert_op4grid_recommender.pypowsybl_backend import SimulationEnvironment  # noqa: E402
from expert_op4grid_recommender.utils import simulation  # noqa: E402

CONTINGENCY, OVERLOAD = "L2-5-1", "L2-4-1"


class Study:
    """IEEE 14 with a line out, its load flows counted from there on."""

    def __init__(self, contingency=CONTINGENCY, dc=False):
        self.env = SimulationEnvironment(network=pypowsybl.network.create_ieee14())
        self.nm = self.env.network_manager
        self.nm._default_dc = dc
        self.nm.run_load_flow()
        self.obs = self.env.get_obs()
        self.contingency = contingency
        self.n1 = self.after(contingency)
        self.variants = set(self.nm.network.get_variant_ids())
        self.solves = []
        run_load_flow = self.nm.run_load_flow

        def counted(*args, **kwargs):
            self.solves.append("DC" if kwargs.get("dc") else "AC")
            return run_load_flow(*args, **kwargs)

        self.nm.run_load_flow = counted

    def after(self, line):
        action = self.env.action_space({"set_line_status": [(line, -1)]})
        obs, _, _, info = self.obs.simulate(action, keep_variant=True)
        assert not info["exception"]
        return obs

    def ids(self, *lines):
        return [list(self.nm.name_line).index(line) for line in lines]

    def check(self, backend, line=OVERLOAD, maintenance=()):
        return backend.check_simu_overloads(
            self.obs, self.n1, self.env.action_space, 0, [self.contingency],
            self.ids(line), list(maintenance))

    def graph(self, backend, line=OVERLOAD, obs=None, **kwargs):
        """Flow table and loadings after the cut, as the overflow graph gets them."""
        table, simulator, *_ = backend.build_overflow_graph(
            self.env, obs or self.n1, self.ids(line), [], [], 0, True, **kwargs)
        return table, simulator.obs_linecut.rho

    def assert_network_untouched(self):
        assert set(self.nm.network.get_variant_ids()) == self.variants
        assert self.nm.network.get_working_variant_id() == self.nm.base_variant_id


def new_backend():
    return make_backend(Backend.PYPOWSYBL, fast_mode=True)


def assert_same_graph(got, expected):
    pd.testing.assert_frame_equal(got[0], expected[0], rtol=0, atol=1e-6)
    np.testing.assert_allclose(got[1], expected[1], rtol=0, atol=1e-9)


@pytest.mark.parametrize("dc", [False, True])
def test_the_graph_shows_the_state_the_check_solved(dc):
    study = Study(dc=dc)
    backend = new_backend()

    assert study.check(backend) == (True, False)
    graph = study.graph(backend, use_dc=dc)

    assert len(study.solves) == 1
    assert_same_graph(graph, study.graph(new_backend(), use_dc=dc))
    assert graph[0]["delta_flows"].abs().max() > 10  # MW: a cut that moves something
    study.assert_network_untouched()


@pytest.mark.parametrize("case, solves", [
    ("another line cut too", 1),
    ("a DC graph on an AC observation", 2),  # the N-1 state in DC, then the cut
    ("other overloads", 1),
    ("another contingency", 1),
    ("the graph asked twice", 1),
])
def test_another_state_is_solved_again(case, solves):
    study = Study()
    backend = new_backend()
    study.check(backend)
    kwargs = {
        "another line cut too": {"extra_lines_to_cut_ids": study.ids("L3-4-1")},
        "a DC graph on an AC observation": {"use_dc": True},
        "other overloads": {"line": "L4-5-1"},
        "another contingency": {"obs": study.after("L1-5-1")},
        "the graph asked twice": {},
    }[case]
    if case == "the graph asked twice":
        study.graph(backend)
    study.solves.clear()

    graph = study.graph(backend, **kwargs)

    assert len(study.solves) == solves
    assert_same_graph(graph, study.graph(new_backend(), **kwargs))


def test_a_new_check_forgets_the_former_cut():
    study = Study()
    backend = new_backend()
    study.check(backend)
    study.check(backend, line="L4-5-1")
    study.solves.clear()

    graph = study.graph(backend)

    assert study.solves == ["AC"]
    assert_same_graph(graph, study.graph(new_backend()))


def test_lines_back_from_maintenance_are_checked_closed():
    """The check closes them and the graph leaves them open: two states."""
    study = Study()
    backend = new_backend()

    assert study.check(backend, maintenance=["L3-4-1"]) == (True, False)
    study.solves.clear()
    study.graph(backend)

    assert study.solves == ["AC"]


def test_same_verdict_as_the_general_check(capsys):
    """Bus 14 only hangs on L13-14-1 once L9-14-1 is out: that cut loses its load."""
    study = Study(contingency="L9-14-1")
    losing_load = []
    for line in study.nm.name_line:
        if line == study.contingency:
            continue
        expected = simulation.check_simu_overloads(
            study.obs, study.n1, study.env.action_space, 0, [study.contingency],
            study.ids(line), [], simulate_kwargs={"fast_mode": True})
        assert study.check(new_backend(), line=line) == expected, line
        if expected == (True, True):
            losing_load.append(line)
    assert losing_load == ["L13-14-1"]
    assert capsys.readouterr().out.count("Load shedding occurred") == 2  # one per check


def test_a_cut_that_does_not_converge_is_not_solved_twice(capsys):
    """A forced graph (DO_FORCE_OVERLOAD_GRAPH_EVEN_IF_GRAPH_BROKEN_APART) shows no
    flow after the cut, as when it failed on its own."""
    study = Study()
    failures = []
    study.nm.run_load_flow = lambda **kwargs: failures.append(kwargs)
    backend = new_backend()

    assert study.check(backend) == (False, False)
    assert "Simulation failed" in capsys.readouterr().out
    graph = study.graph(backend)

    assert len(failures) == 1
    assert not graph[0]["new_flows"].any() and not graph[1].any()
    assert_same_graph(graph, study.graph(new_backend()))
    study.assert_network_untouched()


def test_an_error_during_the_check_reads_as_a_failure(monkeypatch, capsys):
    study = Study()
    backend = new_backend()
    study.check(backend)
    with monkeypatch.context() as patched:
        patched.setattr(study.nm, "disconnect_lines_batch", lambda lines: 1 / 0)
        assert study.check(backend) == (False, False)
    assert "division by zero" in capsys.readouterr().out
    study.assert_network_untouched()
    study.solves.clear()

    study.graph(backend)

    assert study.solves == ["AC"]


def test_branch_arrays_follow_name_line():
    """Lines then transformers, an open branch reading 0 (or NaN on request)."""
    study = Study()
    nm = study.nm
    nm.disconnect_line(CONTINGENCY)
    nm.run_load_flow()
    lines, trafos = nm.network.get_lines(), nm.network.get_2_windings_transformers()
    expected = {line: (lines if line in lines.index else trafos).loc[line, ["p1", "i1", "i2"]]
                for line in nm.name_line}

    p1, p1_or_nan = nm.get_line_p1_array(), nm.get_line_p1_array(nan_as_zero=False)
    i1, i2 = nm.get_line_currents_array()

    opened, = study.ids(CONTINGENCY)
    assert np.isnan(p1_or_nan[opened]) and np.isnan(p1_or_nan).sum() == 1
    for k, line in enumerate(nm.name_line):
        if k == opened:
            assert (p1[k], i1[k], i2[k]) == (0.0, 0.0, 0.0)
        else:
            assert (p1[k], i1[k], i2[k]) == tuple(expected[line]) and p1_or_nan[k] == p1[k]
