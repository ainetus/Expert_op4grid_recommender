# Copyright (c) 2025-2026, RTE (https://www.rte-france.com)
# See AUTHORS.txt
# This Source Code Form is subject to the terms of the Mozilla Public License, version 2.0.
# If a copy of the Mozilla Public License, version 2.0 was not distributed with this file,
# you can obtain one at http://mozilla.org/MPL/2.0/.
# SPDX-License-Identifier: MPL-2.0
"""A red-loop path segment opened by another line no longer blocks a
reconnection when lines in service bypass it (``RECONNECTION_BYPASS_MAX_HOPS``).

The graph reproduces a pattern met on an RTE case. The overloaded line UP4-DOWN4
sits on the constrained path UP6 -> UP4 -> DOWN4 -> D2 -> D3. A pocket
P6 - Q6 - Q4 - H4 can be looped back onto it by closing H4-DOWN4. The null-flow
search keeps the shortest path UP6 -> P6 -> ... -> DOWN4, which runs through a
second open line, UP6-P6, while the in-service corridor UP6 - C6 - P6 (one hop
longer) stays gray, outside the red loops. Closing H4-DOWN4 alone does loop the
pocket through the corridor; closing UP6-P6 alone only closes the local loop
UP6 - P6 - C6.
"""

from types import SimpleNamespace

import networkx as nx
import numpy as np
import pytest

from expert_op4grid_recommender import config
from expert_op4grid_recommender.action_evaluation.discovery import ActionDiscoverer
from expert_op4grid_recommender.action_evaluation.discovery._results import new_results

SUBS = ["UP6", "UP4", "DOWN4", "D2", "D3", "R1", "P6", "Q6", "Q4", "H4", "C6"]

# (name, from, to, colour, style, capacity)
LINES = [
    ("TR_UP", "UP6", "UP4", "blue", None, -28.0),
    ("OVERLOADED", "UP4", "DOWN4", "black", None, -61.0),
    ("CP2", "DOWN4", "D2", "blue", None, -61.0),
    ("CP3", "D2", "D3", "blue", None, -61.0),
    ("LOOP1", "UP6", "R1", "coral", None, 29.0),
    ("LOOP2", "R1", "D3", "coral", None, 29.0),
    ("OPEN_UP_P", "UP6", "P6", "coral", "dashed", 0.0),
    ("PQ", "P6", "Q6", "coral", None, 0.0),
    ("TQ1", "Q6", "Q4", "coral", None, 0.0),
    ("TQ_OPEN", "Q6", "Q4", "coral", "dashed", 0.0),
    ("QH", "Q4", "H4", "coral", None, 0.0),
    ("OPEN_H_DOWN", "H4", "DOWN4", "coral", "dashed", 0.0),
    ("CORR1", "UP6", "C6", "gray", None, 0.0),
    ("CORR2", "C6", "P6", "gray", None, 0.0),
    # The contingency: out of service, but neither dashed nor dotted.
    ("CONTINGENCY", "UP4", "DOWN4", "gray", None, 0.0),
]
OPEN_LINES = ["OPEN_UP_P", "TQ_OPEN", "OPEN_H_DOWN"]
POCKET_PATH = ["UP6", "P6", "Q6", "Q4", "H4", "DOWN4"]
RED_LOOP_PATHS = [POCKET_PATH, ["UP6", "R1", "D3"]]


def _make_discoverer(lines=LINES, open_lines=OPEN_LINES, lines_defaut=("CONTINGENCY",)):
    subs = list(SUBS) + sorted({s for line in lines for s in line[1:3]} - set(SUBS))
    sub_id = {s: i for i, s in enumerate(subs)}
    g = nx.MultiDiGraph()
    for name, u, v, color, style, capacity in lines:
        attrs = {"name": name, "color": color, "capacity": capacity}
        if style:
            attrs["style"] = style
        g.add_edge(sub_id[u], sub_id[v], **attrs)

    out_of_service = set(open_lines) | set(lines_defaut)
    obs = SimpleNamespace(
        name_sub=np.array(subs),
        name_line=np.array([line[0] for line in lines]),
        line_or_to_subid=np.array([sub_id[line[1]] for line in lines]),
        line_ex_to_subid=np.array([sub_id[line[2]] for line in lines]),
        line_status=np.array([line[0] not in out_of_service for line in lines]),
    )
    d = ActionDiscoverer.__new__(ActionDiscoverer)
    d.g_overflow = SimpleNamespace(g=g)
    d.obs = obs
    d.obs_defaut = obs
    d.all_disconnected_lines = list(open_lines)
    d.lines_defaut = list(lines_defaut)
    d.action_space = lambda action_dict: action_dict
    d.check_action_simulation = False
    d.results = new_results()
    return d


@pytest.fixture(autouse=True)
def _constant_delta_theta(monkeypatch):
    monkeypatch.setattr(
        "expert_op4grid_recommender.action_evaluation.discovery._line_reconnection.get_delta_theta_line",
        lambda obs, line_id: 0.1,
    )


@pytest.fixture
def max_hops(monkeypatch):
    def _set(value):
        monkeypatch.setattr(config, "RECONNECTION_BYPASS_MAX_HOPS", value)
    _set(3)
    return _set


def _accepted(d, candidates=OPEN_LINES, paths=RED_LOOP_PATHS):
    d.verify_relevant_reconnections(set(candidates), [list(p) for p in paths])
    return {action_id[len("reco_"):] for action_id in d.identified_reconnections}


def test_corridor_bypass_unblocks_the_loop_closing_line(max_hops, capsys):
    assert _accepted(_make_discoverer()) == {"OPEN_H_DOWN"}
    out = capsys.readouterr().out
    assert "OPEN_H_DOWN: OPEN_UP_P open, bypassed via UP6-C6-P6." in out
    assert "Skipping OPEN_UP_P: Path potentially blocked by OPEN_H_DOWN." in out
    assert "Skipping TQ_OPEN: Path potentially blocked by OPEN_H_DOWN." in out
    assert "Bypass check: 1 of 2 open segments" in out
    # One search per open segment: the corridor found for UP6-P6 avoids the
    # other substations of the path, so the path needs no search of its own.
    assert "(2 searches," in out


def test_zero_hops_keeps_the_parallel_line_only_test(max_hops, capsys):
    max_hops(0)
    assert _accepted(_make_discoverer()) == set()
    assert "Bypass check" not in capsys.readouterr().out


def test_detour_longer_than_the_limit_does_not_bypass(max_hops):
    long_corridor = [line for line in LINES if not line[0].startswith("CORR")] + [
        ("CORR1", "UP6", "C6", "gray", None, 0.0),
        ("CORR2", "C6", "X6", "gray", None, 0.0),
        ("CORR3", "X6", "Y6", "gray", None, 0.0),
        ("CORR4", "Y6", "P6", "gray", None, 0.0),
    ]
    assert _accepted(_make_discoverer(lines=long_corridor)) == set()
    max_hops(4)
    assert _accepted(_make_discoverer(lines=long_corridor)) == {"OPEN_H_DOWN"}


def test_detour_never_uses_the_contingency_line(max_hops):
    # H4-UP4 would bypass H4-DOWN4 through the contingency line UP4-DOWN4,
    # which is out of service although it carries no dashed / dotted style.
    lines = LINES + [("HU", "H4", "UP4", "gray", None, 0.0)]
    assert "OPEN_UP_P" not in _accepted(_make_discoverer(lines=lines))


def test_detour_never_runs_along_the_constrained_path(max_hops):
    # P6-UP4 would bypass UP6-P6 through the blue transformer UP6-UP4.
    lines = [line for line in LINES if not line[0].startswith("CORR")] + [
        ("PU", "P6", "UP4", "gray", None, 0.0)
    ]
    assert _accepted(_make_discoverer(lines=lines)) == set()


def test_detour_never_goes_through_another_substation_of_the_path(max_hops):
    # UP6-C6-Q6 reaches the pocket at Q6, already on the path.
    lines = [line for line in LINES if line[0] != "CORR2"] + [
        ("CORR2", "C6", "Q6", "gray", None, 0.0)
    ]
    assert _accepted(_make_discoverer(lines=lines)) == set()


def test_fallback_path_check_without_caches_uses_the_bypass(max_hops):
    d = _make_discoverer()
    has_path, path, blocker = d._check_other_reconnectable_line_on_path(
        "OPEN_H_DOWN", [POCKET_PATH]
    )
    assert has_path is True and path == POCKET_PATH and blocker is None
    has_path, _, blocker = d._check_other_reconnectable_line_on_path(
        "OPEN_UP_P", [POCKET_PATH]
    )
    assert has_path is False and blocker == "OPEN_H_DOWN"


def test_find_local_bypass_is_a_bounded_shortest_path():
    adjacency = {"a": {"b", "x"}, "b": {"a", "c"}, "c": {"b", "d"}, "x": {"a", "d"}, "d": {"c", "x"}}
    find = ActionDiscoverer._find_local_bypass
    assert find(adjacency, "a", "d", max_hops=3) == ["a", "x", "d"]
    assert find(adjacency, "a", "d", max_hops=3, forbidden={"x"}) == ["a", "b", "c", "d"]
    assert find(adjacency, "a", "d", max_hops=2, forbidden={"x"}) is None
    assert find(adjacency, "a", "d", max_hops=0) is None
