# Copyright (c) 2025-2026, RTE (https://www.rte-france.com)
# See AUTHORS.txt
# This Source Code Form is subject to the terms of the Mozilla Public License, version 2.0.
# SPDX-License-Identifier: MPL-2.0
"""A grid that does not converge once the overloads are cut: the graph is built
in DC, and the actions are still assessed on the AC states of the study.

A DC load flow computes no current. When the DC states stayed in the context,
every loading read 0 there: no injection action was scored, and an action
simulated afterwards showed 0 %.
"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("pypowsybl")

from expert_op4grid_recommender import config, pipeline
from expert_op4grid_recommender.backends import Backend
from expert_op4grid_recommender.models._expert_discovery import _states_in_dc

CONTINGENCY = "P.SAOL31RONCI"


@pytest.fixture(autouse=True)
def small_grid():
    saved = config.get_settings()
    config.override_settings(
        ENV_NAME="bare_env_small_grid_test",
        FILE_ACTION_SPACE_DESC="reduced_model_actions_test_pypowsybl.json",
        DO_VISUALIZATION=False,
        MIN_LOAD_SHEDDING=1,
    )
    yield
    config.override_settings(saved)


def _after_step1(cut_converges: bool):
    """The study after step 1, its overload check answering ``cut_converges``."""
    context = pipeline.run_analysis_step1(
        analysis_date=None, current_timestep=0,
        current_lines_defaut=[CONTINGENCY], backend=Backend.PYPOWSYBL,
    )
    if not cut_converges:
        context.backend.check_simu_overloads = lambda *args, **kwargs: (False, False)
    return context


def _an_opening(context):
    """The N-1 state with one more line open."""
    line = next(name for name, flow in zip(context.obs.name_line, context.obs_simu_defaut.a_or)
                if flow > 10 and name not in context.lines_overloaded_names)
    action = context.env.action_space({"set_line_status": [(line, -1)]})
    obs, _, _, info = context.obs_simu_defaut.simulate(action)
    assert not info["exception"]
    return obs


def _voltages(env):
    return env.network_manager.network.get_buses()["v_mag"]


def _assert_in_ac(env, voltages):
    nm = env.network_manager
    assert not (nm._default_dc or env._use_dc or env._dc_escalation_pending)
    assert nm.network.get_working_variant_id() == nm.base_variant_id
    # A DC load flow computes no voltage.
    pd.testing.assert_series_equal(_voltages(env), voltages, rtol=1e-6)


def _forbid_reload(context):
    def reload(*args, **kwargs):
        raise AssertionError("the network was read again")
    context.backend.get_env_first_obs = reload


def test_only_the_graph_is_in_dc():
    context = _after_step1(cut_converges=False)
    study = context.env, context.obs, context.obs_simu_defaut
    voltages, before = _voltages(context.env), _an_opening(context)

    pipeline.run_analysis_step2_graph(context)

    assert context.use_dc
    assert (context.env, context.obs, context.obs_simu_defaut) == study
    _assert_in_ac(context.env, voltages)
    after = _an_opening(context)
    assert after.rho.max() > 0.1
    np.testing.assert_array_equal(after.rho, before.rho)


def test_the_graph_is_the_one_of_the_dc_states():
    context = _after_step1(cut_converges=False)
    pipeline.run_analysis_step2_graph(context)

    in_dc = _after_step1(cut_converges=False)
    env, _, n_1 = in_dc.backend.switch_to_dc(
        in_dc.env, None, 0, [CONTINGENCY], in_dc.lines_overloaded_ids_kept, [])
    expected, *_ = in_dc.backend.build_overflow_graph(
        env, n_1, in_dc.lines_overloaded_ids_kept, in_dc.non_connected_reconnectable_lines,
        in_dc.lines_non_reconnectable, 0, config.DO_CONSOLIDATE_GRAPH, use_dc=True)

    pd.testing.assert_frame_equal(context.df_of_g, expected)
    in_ac = pipeline.run_analysis_step2_graph(_after_step1(cut_converges=True))
    assert not in_ac.df_of_g["delta_flows"].equals(expected["delta_flows"])


def test_the_actions_are_assessed_on_the_states_of_the_study():
    context = _after_step1(cut_converges=False)
    n_1 = context.obs_simu_defaut.rho[context.lines_overloaded_ids]
    assert n_1.max() > 1
    pipeline.run_analysis_step2_graph(context)
    _forbid_reload(context)

    result = pipeline.run_analysis_step2_discovery(context)

    assert result.prioritized_actions
    for card in result.prioritized_actions.values():
        np.testing.assert_array_equal(card.rho_before, n_1)
        assert card.max_rho > 0.1 or card.non_convergence
    # An injection action needs the loading of the overload.
    assert result.action_scores["load_shedding"]["scores"]


def test_a_graph_that_fails_leaves_the_study_in_ac():
    context = _after_step1(cut_converges=False)
    voltages = _voltages(context.env)

    def fail(*args, **kwargs):
        raise RuntimeError("no graph")
    context.backend.build_overflow_graph = fail

    with pytest.raises(RuntimeError, match="no graph"):
        pipeline.run_analysis_step2_graph(context)

    _assert_in_ac(context.env, voltages)
    assert _an_opening(context).rho.max() > 0.1


def test_a_dc_graph_by_choice_keeps_the_study():
    config.override_settings(USE_DC_FOR_OVERFLOW_GRAPH=True)
    context = _after_step1(cut_converges=True)
    env = context.env
    pipeline.run_analysis_step2_graph(context)
    _forbid_reload(context)

    result = pipeline.run_analysis_step2_discovery(context)

    assert context.use_dc and context.env is env
    assert result.prioritized_actions


@pytest.mark.parametrize("use_dc, is_pypowsybl, study_in_dc, expected", [
    (False, True, False, False),
    (True, True, False, False),   # the graph alone
    (True, True, True, True),     # USE_DC_LOAD_FLOW
    (True, False, None, True),    # grid2op: another environment, in DC
])
def test_the_states_are_read_again_only_when_they_are_dc_ones(use_dc, is_pypowsybl, study_in_dc, expected):
    n_1 = SimpleNamespace(_network_manager=SimpleNamespace(_default_dc=study_in_dc))
    assert _states_in_dc({"use_dc": use_dc, "is_pypowsybl": is_pypowsybl, "obs_simu_defaut": n_1}) is expected
