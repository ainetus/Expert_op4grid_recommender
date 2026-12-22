# Copyright (c) 2025-2026, RTE (https://www.rte-france.com)
# See AUTHORS.txt
# This Source Code Form is subject to the terms of the Mozilla Public License, version 2.0.
# If a copy of the Mozilla Public License, version 2.0 was not distributed with this file,
# you can obtain one at http://mozilla.org/MPL/2.0/.
# SPDX-License-Identifier: MPL-2.0
"""``NULL_FLOW_SINGLE_RECONNECTION_PATHS`` reaches ExpertOp4Grid's null-flow step
(``single_reconnection_paths``) when the installed release has the option."""

from unittest.mock import MagicMock, patch

import networkx as nx
import numpy as np
import pandas as pd
import pytest

from expert_op4grid_recommender import config
from expert_op4grid_recommender.graph_analysis.null_flow_options import null_flow_kwargs


class _GraphWithOption:
    def add_relevant_null_flow_lines_all_paths(
            self, structured_graph, non_connected_lines, non_reconnectable_lines=(),
            capacity_weighted=False, single_reconnection_paths=True):
        pass


class _GraphWithoutOption:
    def add_relevant_null_flow_lines_all_paths(
            self, structured_graph, non_connected_lines, non_reconnectable_lines=(),
            capacity_weighted=False):
        pass


@pytest.fixture
def setting(monkeypatch):
    def _set(value):
        monkeypatch.setattr(config, "NULL_FLOW_SINGLE_RECONNECTION_PATHS", value)
    return _set


def test_on_by_default():
    assert config.NULL_FLOW_SINGLE_RECONNECTION_PATHS is True
    assert null_flow_kwargs(_GraphWithOption()) == {"single_reconnection_paths": True}


def test_setting_off_is_passed_explicitly(setting):
    # ExpertOp4Grid turns the option on by default: off must be said.
    setting(False)
    assert null_flow_kwargs(_GraphWithOption()) == {"single_reconnection_paths": False}


def test_release_without_the_option_gets_no_keyword():
    assert null_flow_kwargs(_GraphWithoutOption()) == {}


def test_installed_expertop4grid_takes_the_option():
    # The floor (expertop4grid >= 0.3.5) has it: only an older, stale install skips.
    graphs = pytest.importorskip("alphaDeesp.core.graphsAndPaths")
    if not null_flow_kwargs(graphs.OverFlowGraph):
        pytest.skip("expertop4grid < 0.3.5 installed")
    assert null_flow_kwargs(graphs.OverFlowGraph) == {"single_reconnection_paths": True}


@patch("expert_op4grid_recommender.pypowsybl_backend.overflow_analysis.AlphaDeespAdapter")
def test_pypowsybl_builder_forwards_the_setting(MockAdapter, setting):
    from expert_op4grid_recommender.pypowsybl_backend.overflow_analysis import (
        build_overflow_graph_pypowsybl,
    )

    adapter = MagicMock()
    adapter.get_dataframe.return_value = pd.DataFrame({
        "new_flows_swapped": pd.Series([], dtype=bool),
        "delta_flows": pd.Series([], dtype=float),
        "idx_or": pd.Series([], dtype=int),
        "idx_ex": pd.Series([], dtype=int),
    })
    MockAdapter.return_value = adapter
    obs = MagicMock()
    obs.name_line = np.array([])
    obs.name_sub = np.array(["sub0", "sub1"])

    for value in (True, False):
        setting(value)
        with patch("alphaDeesp.core.graphsAndPaths.OverFlowGraph") as MockOFG, patch(
                "alphaDeesp.core.graphsAndPaths.Structured_Overload_Distribution_Graph") as MockSODG:
            g_overflow = MagicMock()
            g_overflow.g = nx.DiGraph()
            MockOFG.return_value = g_overflow
            dist = MockSODG.return_value
            dist.g_only_red_components.nodes = []
            dist.constrained_path.full_n_constrained_path.return_value = []
            build_overflow_graph_pypowsybl(
                MagicMock(), obs, overloaded_line_ids=[0],
                non_connected_reconnectable_lines=["L1"], lines_non_reconnectable=["L2"],
                timestep=0, do_consolidate_graph=False)
        kwargs = g_overflow.add_relevant_null_flow_lines_all_paths.call_args.kwargs
        assert kwargs["single_reconnection_paths"] is value
        assert kwargs["non_connected_lines"] == ["L1"]
        assert kwargs["non_reconnectable_lines"] == ["L2"]
