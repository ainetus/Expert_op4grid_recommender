# Copyright (c) 2025-2026, RTE (https://www.rte-france.com)
# See AUTHORS.txt
# This Source Code Form is subject to the terms of the Mozilla Public License, version 2.0.
# If a copy of the MPL was not distributed with this file,
# you can obtain one at http://mozilla.org/MPL/2.0/.
# SPDX-License-Identifier: MPL-2.0
"""Line disconnection discovery and scoring mixin."""
from collections import defaultdict
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from expert_op4grid_recommender.utils.helpers import sort_actions_by_score

class LineDisconnectionMixin:
    """Line disconnection discovery and scoring mixin."""

    def compute_disconnection_score(self, lines_in_action: set) -> float:
        """
        Computes a heuristic score for a line disconnection action based on its redispatch flow.

        ``max_redispatch`` is the action's own bound: that of the lines its
        redispatch reaches (see :meth:`_disconnection_max_redispatch`). Three
        scoring regimes follow:

        **Constrained** (``min_redispatch < max_redispatch < inf``):
        An asymmetric bell curve between ``min_redispatch`` and ``max_redispatch``,
        peaking closer to ``max_redispatch``.  Negative outside.

        **Empty window** (``max_redispatch <= min_redispatch``):
        No redispatch both relieves the worst overload and keeps the lines the
        action loads under 100 %. The bell would score every such action 0 and
        leave them unsorted; the score is instead minus how far the action
        misses the two bounds, as a fraction of the overloaded flow.

        **Unconstrained** (``max_redispatch == inf``):
        No line in the overflow graph gets overloaded from the redispatch, so
        disconnections are inherently safe.  Score equals the ratio of the
        action's redispatch flow to the overloaded line's flow:
        ``observed_flow / max_overload_flow``, capped at 1.0.
        Disconnecting the overloaded line itself scores 1.0.

        **Overload disconnection priority bonus:**
        When the action directly disconnects one of the overloaded lines (the most
        straightforward corrective action) AND we are in the unconstrained regime
        (no new overloads are created), the score is boosted by adding 1.0.  This
        places such actions in the [1.0, 2.0] range, above all other disconnections
        which remain in the [-inf, 1.0] range.

        Args:
            lines_in_action: Set of line names being disconnected by this action.

        Returns:
            float: The heuristic score for this disconnection action.
        """
        # Shared disconnection/PST flow bounds + capacity map, memoised once per
        # run via _get_disconnection_bounds() (A5: replaces the order-sensitive
        # ``_disco_bounds`` del/lazy protocol shared with PST scoring).
        _bounds = self._get_disconnection_bounds()
        max_overload_flow = _bounds.max_overload_flow
        min_redispatch = _bounds.min_redispatch
        max_redispatch = self._disconnection_max_redispatch(lines_in_action)

        if max_overload_flow < 1e-6:
            return 0.0

        # Sum capacities of lines being disconnected (observed redispatch flow)
        observed_flow = sum(
            _bounds.capacity_map.get(line, 0.0) for line in lines_in_action
        )

        if max_redispatch == float("inf"):
            # Unconstrained regime: simple ratio of observed flow to overloaded
            # line's flow.  All disconnections are safe (no new overloads), so
            # we don't penalise partial relief — score is just how much of the
            # overloaded flow this action redirects: 0 at 0 MW, 1 at full flow.
            score = self._unconstrained_linear_score(
                observed_flow, 0.0, max_overload_flow
            )
            # Priority bonus: directly disconnecting an overloaded line is the most
            # straightforward corrective action and should rank above all other
            # disconnections.  Boost the score by 1.0 so these actions occupy the
            # [1.0, 2.0] range while others stay in [0.0, 1.0].
            overloaded_line_names = {
                self.obs_defaut.name_line[i] for i in self.lines_overloaded_ids
            }
            if lines_in_action.intersection(overloaded_line_names):
                score += 1.0
            return score
        elif max_redispatch <= min_redispatch:
            # Empty window: 0 when the action sits on the bounds, more negative
            # the more it falls short of min_redispatch or exceeds max_redispatch.
            shortfall = max(0.0, min_redispatch - observed_flow)
            excess = max(0.0, observed_flow - max_redispatch)
            return -(shortfall + excess) / max_overload_flow
        else:
            # Constrained regime: bell curve between min and max
            return self._asymmetric_bell_score(
                observed_flow, min_redispatch, max_redispatch
            )

    def _disconnection_max_redispatch(self, lines_in_action: Iterable[str]) -> float:
        """The redispatch this action may push before a line it loads reaches 100 %.

        The global ``max_redispatch`` is the smallest bound over every line that
        cutting the overloaded lines loads past 100 %. A disconnection located
        downstream, on the constrained path, of every point where such a line's
        red loop rejoins that path takes flow off the loop instead of pushing
        flow into it: that line's bound does not apply to it. Falls back to the
        global bound when the binding lines are unknown.
        """
        bounds = self._get_disconnection_bounds()
        if not bounds.binding_constraints:
            return bounds.max_redispatch
        return min(
            (
                max_flow
                for line, max_flow in bounds.binding_constraints.items()
                if not self._lines_downstream_of(lines_in_action, self._red_loop_ends(line))
            ),
            default=float("inf"),
        )

    def _red_loop_ends(self, line_name: str) -> FrozenSet[Any]:
        """Constrained-path nodes where the red loop through ``line_name`` rejoins it.

        Follows the coral (positive redispatch) edges from the line's head, in the
        direction of the redispatched flow, and stops at the first constrained-path
        node of each branch. Empty — the line's bound then applies to every
        disconnection — when the constrained path or the red components are
        unavailable, or when the loop does not bypass the overloaded lines (a cut
        of these lines could not have loaded it: the reading is off).
        """
        if not hasattr(self, "_cached_red_loop_ends"):
            self._cached_red_loop_ends: Dict[str, FrozenSet[Any]] = {}
        if line_name not in self._cached_red_loop_ends:
            successors = self._constrained_path_successors()
            red = getattr(self.g_distribution_graph, "g_only_red_components", None)
            ends: Set[Any] = set()
            if successors is not None and red is not None:
                path_nodes = set(successors).union(*successors.values())
                stack = [head for _tail, head in self._overflow_edges_by_name().get(line_name, [])]
                seen: Set[Any] = set()
                while stack:
                    node = stack.pop()
                    if node in seen:
                        continue
                    seen.add(node)
                    if node in path_nodes:
                        ends.add(node)
                    elif node in red:
                        stack.extend(red.successors(node))
            overloaded_line_names = {
                self.obs_defaut.name_line[i] for i in self.lines_overloaded_ids
            }
            if ends and self._lines_downstream_of(overloaded_line_names, ends):
                ends = set()
            self._cached_red_loop_ends[line_name] = frozenset(ends)
        return self._cached_red_loop_ends[line_name]

    def _lines_downstream_of(self, line_names: Iterable[str], nodes: Iterable[Any]) -> bool:
        """True when every edge of every line starts downstream of every node.

        "Downstream" follows the constrained path in the direction of the flow;
        a node is downstream of itself. False for no node, no line, or a line
        absent from the overflow graph.
        """
        nodes = list(nodes)
        line_names = list(line_names)
        if not nodes or not line_names:
            return False
        edges_by_name = self._overflow_edges_by_name()
        for line in line_names:
            edges = edges_by_name.get(line)
            if not edges:
                return False
            for tail, _head in edges:
                if not all(tail in self._constrained_path_downstream(node) for node in nodes):
                    return False
        return True

    def _constrained_path_successors(self) -> Optional[Dict[Any, Set[Any]]]:
        """Downstream adjacency of the constrained path, or None when unknown.

        The amont edges, the overloaded edges and the aval edges, each oriented
        with the flow (``ConstrainedPath`` of the distribution graph).
        """
        if not hasattr(self, "_cached_constrained_path_successors"):
            successors: Optional[Dict[Any, Set[Any]]] = None
            get_path = getattr(self.g_distribution_graph, "get_constrained_path", None)
            path = get_path() if callable(get_path) else None
            amont = getattr(path, "amont_edges", None)
            aval = getattr(path, "aval_edges", None)
            constrained = getattr(path, "constrained_edge", None)
            if amont is not None and aval is not None and constrained:
                if not isinstance(constrained, list):
                    constrained = [constrained]
                successors = defaultdict(set)
                for edge in list(amont) + list(constrained) + list(aval):
                    successors[edge[0]].add(edge[1])
            self._cached_constrained_path_successors = successors
        return self._cached_constrained_path_successors

    def _constrained_path_downstream(self, node: Any) -> Set[Any]:
        """``node`` and every node the constrained path reaches from it."""
        if not hasattr(self, "_cached_constrained_path_downstream"):
            self._cached_constrained_path_downstream: Dict[Any, Set[Any]] = {}
        if node not in self._cached_constrained_path_downstream:
            successors = self._constrained_path_successors() or {}
            reached: Set[Any] = set()
            stack = [node]
            while stack:
                current = stack.pop()
                if current not in reached:
                    reached.add(current)
                    stack.extend(successors.get(current, ()))
            self._cached_constrained_path_downstream[node] = reached
        return self._cached_constrained_path_downstream[node]

    def _overflow_edges_by_name(self) -> Dict[str, List[Tuple[Any, Any]]]:
        """``{line_name: [(tail, head), …]}`` over the overflow graph's edges."""
        if not hasattr(self, "_cached_overflow_edges_by_name"):
            self._get_edge_data_cache()
            edges_by_name: Dict[str, List[Tuple[Any, Any]]] = defaultdict(list)
            for key, name in self._cached_edge_names.items():
                edges_by_name[name].append((key[0], key[1]))
            self._cached_overflow_edges_by_name = dict(edges_by_name)
        return self._cached_overflow_edges_by_name

    def find_relevant_disconnections(self, lines_constrained_path_names: List[str]):
        """
        Finds and evaluates relevant line disconnections on the constrained path.

        Each identified disconnection is scored using an asymmetric bell curve based on
        the line's redispatch flow relative to min/max acceptable bounds.

        Populates ``self.identified_disconnections``, ``self.effective_disconnections``,
        ``self.ineffective_disconnections``, ``self.ignored_disconnections``,
        and ``self.scores_disconnections``.

        Args:
            lines_constrained_path_names (List[str]): List of line names on the constrained path.
        """
        identified, effective, ineffective, ignored = {}, [], [], []
        scores_map: Dict[str, float] = {}
        act_defaut = self._create_default_action(self.action_space, self.lines_defaut)

        overloaded_line_names = {
            self.obs_defaut.name_line[i] for i in self.lines_overloaded_ids
        }
        print(f"Evaluating {len(self.actions_unfiltered)} potential disconnections...")
        for action_id in sorted(
            list(self.actions_unfiltered)
        ):  # as order in a set is no fixed, and since the order will matter in the subset of actions selected, fix the order for full reproducibility
            action_desc = self.dict_action[action_id]
            action_type = self.classifier.identify_action_type(
                action_desc, by_description=True
            )

            if "open_line" in action_type:
                content = action_desc.get("content", {}).get("set_bus", {})
                lines_in_action = set(
                    list(content.get("lines_ex_id", {}).keys())
                    + list(content.get("lines_or_id", {}).keys())
                )

                # Include actions on the constrained path OR that directly disconnect an overloaded
                # line (the most straightforward corrective action deserves consideration even if
                # not strictly on the alphaDeesp-computed constrained path).
                is_on_constrained_path = bool(
                    lines_in_action.intersection(set(lines_constrained_path_names))
                )
                is_overload_disconnection = bool(
                    lines_in_action.intersection(overloaded_line_names)
                )
                if is_on_constrained_path or is_overload_disconnection:
                    action = self.action_space(action_desc["content"])
                    identified[action_id] = action

                    # Compute heuristic score
                    score = self.compute_disconnection_score(lines_in_action)
                    scores_map[action_id] = score

                    if self.check_action_simulation:
                        is_rho_reduction, _ = self._check_rho_reduction(
                            self.obs,
                            self.timestep,
                            act_defaut,
                            action,
                            self.lines_overloaded_ids,
                            self.act_reco_maintenance,
                            self.lines_we_care_about,
                        )
                        if is_rho_reduction:
                            print(f"{action_id} reduces overloads (score: {score:.3f})")
                            effective.append(action_id)
                        else:
                            print(f"{action_id} is not effective (score: {score:.3f})")
                            ineffective.append(action_id)
                    else:
                        print(f"  {action_id} identified (score: {score:.3f})")
                else:
                    ignored.append(action_id)
            else:
                ignored.append(action_id)

        print(
            f"  Found {len(effective)} effective, {len(ineffective)} ineffective disconnections."
        )

        # Sort identified disconnections by score descending (higher score = better candidate)
        map_action_score_disco = {
            action_id: {"action": action, "score": scores_map[action_id]}
            for action_id, action in identified.items()
        }
        sorted_actions, _, _ = sort_actions_by_score(map_action_score_disco)
        self.identified_disconnections = sorted_actions
        self.effective_disconnections = effective
        self.ineffective_disconnections = ineffective
        self.ignored_disconnections = ignored
        self.scores_disconnections = scores_map

        # Capture the computed bounds into params — but only when scoring
        # actually ran (i.e. there were candidates), preserving the historical
        # "empty params when no candidate was scored" behaviour. The memoised
        # ``_cached_disconnection_bounds`` is set exactly when
        # ``compute_disconnection_score`` first called ``_get_disconnection_bounds``,
        # so its presence is the byte-identical replacement for the old
        # ``hasattr(self, "_disco_bounds")`` guard.
        if hasattr(self, "_cached_disconnection_bounds"):
            _bounds = self._cached_disconnection_bounds
            max_overload_flow = _bounds.max_overload_flow
            min_redispatch = _bounds.min_redispatch
            max_redispatch = _bounds.max_redispatch
            if max_redispatch == float("inf"):
                # Unconstrained regime: linear ramp, peak at max_overload_flow
                self.params_disconnections = {
                    "regime": "unconstrained",
                    "min_redispatch": min_redispatch,
                    "max_overload_flow": max_overload_flow,
                }
            else:
                # Constrained regime: bell curve
                # Peak redispatch: x_peak = (alpha-1)/(alpha+beta-2) = 2/2.5 = 0.8
                peak_redispatch = min_redispatch + 0.8 * (
                    max_redispatch - min_redispatch
                )
                self.params_disconnections = {
                    "regime": "constrained",
                    "min_redispatch": min_redispatch,
                    "max_redispatch": max_redispatch,
                    "peak_redispatch": peak_redispatch,
                    # Each line's own bound: a disconnection that its redispatch
                    # does not reach is not held to it.
                    "binding_lines": dict(_bounds.binding_constraints),
                }
        else:
            self.params_disconnections = {}
