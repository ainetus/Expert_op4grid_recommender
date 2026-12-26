#!/usr/bin/python3
# Copyright (c) 2025-2026, RTE (https://www.rte-france.com)
# See AUTHORS.txt
# This Source Code Form is subject to the terms of the Mozilla Public License, version 2.0.
# If a copy of the Mozilla Public License, version 2.0 was not distributed with this file,
# you can obtain one at http://mozilla.org/MPL/2.0/.
# SPDX-License-Identifier: MPL-2.0
# This file is part of expert_op4grid_recommender.

"""
REPAS to Grid2Op Action Conversion Module

This module provides optimized functions for converting REPAS actions to Grid2Op format.

Key optimizations:
- **NO VARIANT CLONING**: Uses analytical topology computation via Union-Find algorithm
- Vectorized pandas operations instead of row-by-row iteration
- Pre-cached network topology data for batch processing
- Set-based lookups for O(1) voltage level filtering

The main performance gain comes from avoiding pypowsybl's clone_variant/remove_variant
operations, which are expensive. Instead, we simulate the switch topology changes
in pure Python using a Union-Find (disjoint set) data structure.
"""

from typing import List, Dict, Iterator, Optional, Set, Tuple
import warnings
from collections import defaultdict

import pandas as pd
from pandas import DataFrame
from pypowsybl.network import Network

from expert_op4grid_recommender.utils import repas


# =============================================================================
# pypowsybl version compatibility helpers
# =============================================================================

def _is_node_breaker_network(network: Network) -> bool:
    """
    Detect whether the network uses node-breaker topology.

    Checks the topology_kind attribute of voltage levels. Returns True if
    any voltage level uses NODE_BREAKER topology.
    """
    vls = network.get_voltage_levels(attributes=['topology_kind'])
    if vls.empty or 'topology_kind' not in vls.columns:
        return False
    return (vls['topology_kind'] == 'NODE_BREAKER').any()


def _node_breaker_node_id(vl_id: str, node: int) -> str:
    """
    Build a unique string node identifier for node-breaker topology.

    In node-breaker mode, nodes are integers local to each voltage level.
    We prefix with the VL ID to make them globally unique, matching the
    format used for bus-breaker bus IDs.

    Parameters
    ----------
    vl_id : str
        Voltage level ID
    node : int
        Integer node number within the voltage level

    Returns
    -------
    str
        Unique node identifier, e.g. "VL_xxx#3"
    """
    return f"{vl_id}#{node}"


def _get_injection_with_bus_breaker_info(network: Network, getter_name: str,
                                          node_breaker: bool = False) -> pd.DataFrame:
    """
    Get injection DataFrame with bus-breaker bus information.

    Handles both bus-breaker and node-breaker topologies. In node-breaker mode,
    uses the 'node' column (integer) and converts to a VL-prefixed string ID
    for consistency with the Union-Find algorithm.

    Parameters
    ----------
    network : Network
        The pypowsybl network
    getter_name : str
        Name of the getter method ('get_loads', 'get_generators', 'get_shunt_compensators')
    node_breaker : bool
        If True, use node-breaker column ('node') instead of bus-breaker columns

    Returns
    -------
    pd.DataFrame
        DataFrame with 'bus_breaker_bus_id' and 'voltage_level_id' columns
    """
    getter = getattr(network, getter_name)

    # Narrow to the attributes we actually consume below. Measured ~30-55 %
    # faster than `all_attributes=True` on large pypowsybl networks (many
    # unused columns like energy_source, max_p, etc. are skipped).
    if node_breaker:
        # Node-breaker grids expose an integer `node` column on injections.
        try:
            df = getter(attributes=['voltage_level_id', 'node'])
        except Exception:
            # Unknown attribute on this pypowsybl version — fall back.
            df = getter(all_attributes=True)
    else:
        # Bus-breaker grids use one of these bus columns (in priority order).
        # We request all three candidates upfront; pypowsybl returns the
        # ones available on this network.
        try:
            df = getter(attributes=[
                'voltage_level_id',
                'bus_breaker_bus_id', 'connectable_bus_id', 'bus_id',
            ])
        except Exception:
            df = getter(all_attributes=True)

    if df.empty:
        # Return empty DataFrame with expected columns
        return pd.DataFrame(columns=['bus_breaker_bus_id', 'voltage_level_id'])

    if node_breaker and 'node' in df.columns:
        # Node-breaker mode: use integer node, prefixed with VL ID for uniqueness.
        # Vectorized — the previous iterrows loop was O(n_injections) Python
        # calls on ~8 600 loads / ~6 300 generators, measured at ~300 ms per
        # getter on PyPSA-EUR France. Pandas string ops drop this to ~10 ms.
        mask = df['node'].notna()
        # NaN-safe int cast: fill NaN then overwrite those rows with None.
        bus_series = (
            df['voltage_level_id'].astype(str)
            + '#'
            + df['node'].where(mask, 0).astype('int64').astype(str)
        )
        bus_series[~mask] = None
        result = pd.DataFrame({
            'bus_breaker_bus_id': bus_series,
            'voltage_level_id': df['voltage_level_id']
        }, index=df.index)
        return result

    # Bus-breaker mode: priority order: bus_breaker_bus_id > connectable_bus_id > bus_id
    bus_col = None
    for candidate in ['bus_breaker_bus_id', 'connectable_bus_id', 'bus_id']:
        if candidate in df.columns:
            bus_col = candidate
            break

    if bus_col is None:
        raise ValueError(f"Cannot find bus column in {getter_name}. Available columns: {list(df.columns)}")

    # Build result DataFrame
    result = pd.DataFrame({
        'bus_breaker_bus_id': df[bus_col],
        'voltage_level_id': df['voltage_level_id']
    }, index=df.index)

    return result


def _get_branch_with_bus_breaker_info(network: Network, getter_name: str,
                                       node_breaker: bool = False) -> pd.DataFrame:
    """
    Get branch DataFrame with bus-breaker bus information for both ends.

    Handles both bus-breaker and node-breaker topologies. In node-breaker mode,
    uses the 'node1'/'node2' columns (integers) and converts to VL-prefixed
    string IDs for consistency with the Union-Find algorithm.

    Parameters
    ----------
    network : Network
        The pypowsybl network
    getter_name : str
        Name of the getter method ('get_branches', 'get_lines')
    node_breaker : bool
        If True, use node-breaker columns ('node1', 'node2') instead of bus-breaker

    Returns
    -------
    pd.DataFrame
        DataFrame with 'bus_breaker_bus1_id', 'bus_breaker_bus2_id',
        'voltage_level1_id', 'voltage_level2_id' columns
    """
    getter = getattr(network, getter_name)

    # Narrow attributes — same optimisation as in
    # `_get_injection_with_bus_breaker_info`. `connected1`/`connected2`
    # were historically requested under the assumption they were read
    # downstream, but the returned DataFrame (`_branches_df`/`_lines_df`)
    # only exposes `bus_breaker_bus{1,2}_id` + `voltage_level{1,2}_id`.
    # `detect_non_reconnectable_lines` in `helpers_pypowsybl` runs a
    # separate `get_branches`/`get_lines` query to get the connection
    # state — so these attributes were pure waste here. Dropping them
    # saves ~15 ms per call on the 11 k-branch PyPSA-EUR France grid.
    if node_breaker:
        try:
            df = getter(attributes=[
                'voltage_level1_id', 'voltage_level2_id',
                'node1', 'node2',
            ])
        except Exception:
            df = getter(all_attributes=True)
    else:
        try:
            df = getter(attributes=[
                'voltage_level1_id', 'voltage_level2_id',
                'bus_breaker_bus1_id', 'bus_breaker_bus2_id',
                'connectable_bus1_id', 'connectable_bus2_id',
                'bus1_id', 'bus2_id',
            ])
        except Exception:
            df = getter(all_attributes=True)

    if df.empty:
        # Return empty DataFrame with expected columns
        return pd.DataFrame(columns=['bus_breaker_bus1_id', 'bus_breaker_bus2_id',
                                      'voltage_level1_id', 'voltage_level2_id'])

    if node_breaker and 'node1' in df.columns and 'node2' in df.columns:
        # Node-breaker mode: use integer nodes, prefixed with VL ID.
        # Vectorized — previous iterrows on ~11 000 branches + 8 600 lines
        # was ~1 600 ms combined. Pandas string ops drop this to ~30 ms.
        mask1 = df['node1'].notna()
        bus1_series = (
            df['voltage_level1_id'].astype(str)
            + '#'
            + df['node1'].where(mask1, 0).astype('int64').astype(str)
        )
        bus1_series[~mask1] = None

        mask2 = df['node2'].notna()
        bus2_series = (
            df['voltage_level2_id'].astype(str)
            + '#'
            + df['node2'].where(mask2, 0).astype('int64').astype(str)
        )
        bus2_series[~mask2] = None

        result = pd.DataFrame({
            'bus_breaker_bus1_id': bus1_series,
            'bus_breaker_bus2_id': bus2_series,
            'voltage_level1_id': df['voltage_level1_id'],
            'voltage_level2_id': df['voltage_level2_id']
        }, index=df.index)
        return result

    # Bus-breaker mode
    bus1_col = None
    for candidate in ['bus_breaker_bus1_id', 'connectable_bus1_id', 'bus1_id']:
        if candidate in df.columns:
            bus1_col = candidate
            break

    bus2_col = None
    for candidate in ['bus_breaker_bus2_id', 'connectable_bus2_id', 'bus2_id']:
        if candidate in df.columns:
            bus2_col = candidate
            break

    if bus1_col is None or bus2_col is None:
        raise ValueError(f"Cannot find bus columns in {getter_name}. Available columns: {list(df.columns)}")

    # Build result DataFrame
    result = pd.DataFrame({
        'bus_breaker_bus1_id': df[bus1_col],
        'bus_breaker_bus2_id': df[bus2_col],
        'voltage_level1_id': df['voltage_level1_id'],
        'voltage_level2_id': df['voltage_level2_id']
    }, index=df.index)

    return result


def _get_switches_with_topology(network: Network,
                                  node_breaker: bool = False) -> pd.DataFrame:
    """
    Get switches DataFrame with topology information.

    Handles both bus-breaker and node-breaker topologies. In node-breaker mode,
    uses 'node1'/'node2' columns and converts to VL-prefixed string IDs.

    Parameters
    ----------
    network : Network
        The pypowsybl network
    node_breaker : bool
        If True, use node-breaker columns ('node1', 'node2') with VL-prefixed IDs

    Returns
    -------
    pd.DataFrame
        DataFrame with 'voltage_level_id', 'bus_breaker_bus1_id',
        'bus_breaker_bus2_id', 'open' columns
    """
    # Narrow attributes — `all_attributes=True` returns 10 columns (many
    # unused like `name`, `retained`, `fictitious`). Requesting only what
    # we actually consume downstream (VL id, open flag, and the bus/node
    # endpoints) is ~2× faster on the 85 k switches of PyPSA-EUR France:
    # 173 ms → ~100 ms. The `kind` column was previously requested but
    # unused in this function's post-processing (dropping it saves ~20 ms
    # on pypowsybl's Java→Python serialisation).
    if node_breaker:
        try:
            df = network.get_switches(attributes=[
                'voltage_level_id', 'open', 'node1', 'node2',
            ])
        except Exception:
            df = network.get_switches(all_attributes=True)
    else:
        try:
            df = network.get_switches(attributes=[
                'voltage_level_id', 'open',
                'bus_breaker_bus1_id', 'bus_breaker_bus2_id',
                'node1', 'node2',  # fallback candidates
            ])
        except Exception:
            df = network.get_switches(all_attributes=True)

    if df.empty:
        # Return empty DataFrame with expected columns
        return pd.DataFrame(columns=['voltage_level_id', 'bus_breaker_bus1_id',
                                      'bus_breaker_bus2_id', 'open'])

    if node_breaker and 'node1' in df.columns and 'node2' in df.columns:
        # Node-breaker mode: use integer nodes, prefixed with VL ID.
        # Vectorized — previous iterrows ran twice over ~85 000 switches on
        # PyPSA-EUR France, measured at ~6 100 ms. Pandas string ops drop
        # this to ~80 ms (75× speedup, identical output).
        vl_str = df['voltage_level_id'].astype(str)

        mask1 = df['node1'].notna()
        bus1_series = vl_str + '#' + df['node1'].where(mask1, 0).astype('int64').astype(str)
        bus1_series[~mask1] = None

        mask2 = df['node2'].notna()
        bus2_series = vl_str + '#' + df['node2'].where(mask2, 0).astype('int64').astype(str)
        bus2_series[~mask2] = None

        result = pd.DataFrame({
            'voltage_level_id': df['voltage_level_id'],
            'bus_breaker_bus1_id': bus1_series,
            'bus_breaker_bus2_id': bus2_series,
            'open': df['open']
        }, index=df.index)
        return result

    # Bus-breaker mode
    bus1_col = None
    for candidate in ['bus_breaker_bus1_id', 'node1']:
        if candidate in df.columns:
            # Check that bus_breaker columns have actual values (not empty strings)
            if candidate == 'bus_breaker_bus1_id':
                if (df[candidate] == '').all():
                    continue  # Skip empty bus-breaker columns
            bus1_col = candidate
            break

    bus2_col = None
    for candidate in ['bus_breaker_bus2_id', 'node2']:
        if candidate in df.columns:
            if candidate == 'bus_breaker_bus2_id':
                if (df[candidate] == '').all():
                    continue
            bus2_col = candidate
            break

    if bus1_col is None or bus2_col is None:
        raise ValueError(f"Cannot find bus/node columns in get_switches. Available columns: {list(df.columns)}")

    # Build result DataFrame
    result = pd.DataFrame({
        'voltage_level_id': df['voltage_level_id'],
        'bus_breaker_bus1_id': df[bus1_col],
        'bus_breaker_bus2_id': df[bus2_col],
        'open': df['open']
    }, index=df.index)

    return result


# =============================================================================
# Union-Find (Disjoint Set) for topology computation
# =============================================================================

class UnionFind:
    """
    Union-Find data structure for computing connected bus components.
    
    Used to determine which nodes are electrically connected after switch operations.
    This avoids the need to actually modify the network and read back bus assignments.
    """
    __slots__ = ['parent', 'rank']
    
    def __init__(self, elements: List[str]):
        """Initialize with each element in its own set."""
        self.parent = {e: e for e in elements}
        self.rank = {e: 0 for e in elements}
    
    def find(self, x: str) -> str:
        """Find the root of x with path compression."""
        if self.parent[x] != x:
            self.parent[x] = self.find(self.parent[x])
        return self.parent[x]
    
    def union(self, x: str, y: str) -> None:
        """Unite the sets containing x and y using union by rank."""
        root_x, root_y = self.find(x), self.find(y)
        if root_x != root_y:
            if self.rank[root_x] < self.rank[root_y]:
                root_x, root_y = root_y, root_x
            self.parent[root_y] = root_x
            if self.rank[root_x] == self.rank[root_y]:
                self.rank[root_x] += 1
    
    def get_component_mapping(self) -> Dict[str, int]:
        """
        Get mapping from each element to its component number (1-indexed).
        
        Returns
        -------
        Dict[str, int]
            Mapping from element ID to bus number (1, 2, 3, ...)
        """
        roots = {}
        component_num = 1
        result = {}
        
        for elem in self.parent:
            root = self.find(elem)
            if root not in roots:
                roots[root] = component_num
                component_num += 1
            result[elem] = roots[root]
        
        return result


class _IntUnionFind:
    """
    Integer-indexed Union-Find for internal use within NetworkTopologyCache.

    Uses list indexing instead of dict lookups (~3x faster for small VLs).
    Supports fast cloning via list.copy() to reuse a pre-computed initial state.
    """
    __slots__ = ['parent', 'rank']

    def __init__(self, n: int):
        """Initialize n singletons."""
        self.parent: List[int] = list(range(n))
        self.rank: List[int] = [0] * n

    @classmethod
    def from_state(cls, parent: List[int], rank: List[int]) -> '_IntUnionFind':
        """Clone a pre-computed state (O(n) list copy, avoids re-running all unions)."""
        uf: '_IntUnionFind' = cls.__new__(cls)
        uf.parent = list(parent)
        uf.rank = list(rank)
        return uf

    def find(self, x: int) -> int:
        """Find root with iterative path-halving (no recursion overhead)."""
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, x: int, y: int) -> None:
        """Union by rank."""
        rx, ry = self.find(x), self.find(y)
        if rx == ry:
            return
        if self.rank[rx] < self.rank[ry]:
            rx, ry = ry, rx
        self.parent[ry] = rx
        if self.rank[rx] == self.rank[ry]:
            self.rank[rx] += 1

    def roots(self) -> List[int]:
        """Return the root of every element (applies final path compression)."""
        return [self.find(i) for i in range(len(self.parent))]


# =============================================================================
# Bus number reindexing utility
# =============================================================================

def _reindex_bus_numbers_per_vl(
    set_bus: Dict[str, Dict[str, int]],
    element_to_vl: Dict[str, str]
) -> Dict[str, Dict[str, int]]:
    """
    Reindex bus numbers to sequential values starting at 1, PER VOLTAGE LEVEL.

    This function takes a set_bus dictionary where bus numbers may have gaps
    (e.g., [2, 4, 7]) and reindexes them to sequential numbers starting at 1
    (e.g., [1, 2, 3]). The reindexing is done separately for each voltage level
    to ensure bus numbers are consistent within each substation.
    
    Disconnected elements (bus = -1) are preserved as -1.

    Parameters
    ----------
    set_bus : Dict[str, Dict[str, int]]
        Dictionary with keys 'lines_or_id', 'lines_ex_id', 'loads_id',
        'generators_id', 'shunts_id', each mapping element IDs to bus numbers.
    element_to_vl : Dict[str, str]
        Mapping from element ID to its voltage level ID.

    Returns
    -------
    Dict[str, Dict[str, int]]
        Same structure with bus numbers reindexed to 1, 2, 3, ... per voltage level.
    """
    # 1. Group elements by voltage level and collect bus numbers per VL
    vl_bus_numbers: Dict[str, Set[int]] = defaultdict(set)
    
    for element_dict in set_bus.values():
        for element_id, bus_num in element_dict.items():
            if bus_num > 0 and element_id in element_to_vl:
                vl_id = element_to_vl[element_id]
                vl_bus_numbers[vl_id].add(bus_num)
    
    # 2. Create mapping per voltage level: old_bus -> new_bus (1, 2, 3...)
    vl_bus_mappings: Dict[str, Dict[int, int]] = {}
    for vl_id, bus_nums in vl_bus_numbers.items():
        sorted_buses = sorted(bus_nums)
        vl_bus_mappings[vl_id] = {
            old_bus: new_bus for new_bus, old_bus in enumerate(sorted_buses, start=1)
        }
    
    # 3. Apply the per-VL mapping
    reindexed_set_bus = {}
    for key, element_dict in set_bus.items():
        reindexed_set_bus[key] = {}
        for element_id, bus_num in element_dict.items():
            if bus_num <= 0:
                # Keep disconnected state
                reindexed_set_bus[key][element_id] = bus_num
            elif element_id in element_to_vl:
                vl_id = element_to_vl[element_id]
                if vl_id in vl_bus_mappings and bus_num in vl_bus_mappings[vl_id]:
                    reindexed_set_bus[key][element_id] = vl_bus_mappings[vl_id][bus_num]
                else:
                    reindexed_set_bus[key][element_id] = bus_num
            else:
                reindexed_set_bus[key][element_id] = bus_num
    
    return reindexed_set_bus

# =============================================================================
# Cached Network Topology Data
# =============================================================================

def _by_id(df: pd.DataFrame, column: str) -> dict:
    """``{element id: value of the column}``, from plain lists: read one at a
    time, the values of a string column cost far more (pandas 3)."""
    return dict(zip(df.index.tolist(), df[column].tolist()))


def _rows(df: pd.DataFrame, *columns: str) -> Iterator[tuple]:
    """``(element id, value of each column)`` per row, from plain lists."""
    return zip(df.index.tolist(), *(df[c].tolist() for c in columns))


class NetworkTopologyCache:
    """
    Cache for network switch topology data.
    
    Pre-computes and stores:
    - Switch connectivity (which nodes each switch connects)
    - Element-to-node mappings (which node each load/gen/branch terminal is on)
    - Initial switch states
    
    This allows computing the resulting bus topology for any switch configuration
    without modifying the actual pypowsybl network.
    """
    
    def __init__(self, n: Network):
        """
        Build topology cache from network.

        Parameters
        ----------
        n : Network
            The pypowsybl network object.
        """
        self.network = n

        # Detect node-breaker topology
        self._node_breaker = _is_node_breaker_network(n)

        # Get switch data with topology information (using compatibility helper)
        self._switches_df = _get_switches_with_topology(n, node_breaker=self._node_breaker)

        # Get element DataFrames with bus connections (using compatibility helpers)
        # In node-breaker mode, uses 'node' columns with VL-prefixed string IDs
        self._loads_df = _get_injection_with_bus_breaker_info(n, 'get_loads', node_breaker=self._node_breaker)
        self._generators_df = _get_injection_with_bus_breaker_info(n, 'get_generators', node_breaker=self._node_breaker)
        self._shunts_df = _get_injection_with_bus_breaker_info(n, 'get_shunt_compensators', node_breaker=self._node_breaker)

        # For branches, get bus connection info (node-breaker uses node1/node2)
        self._branches_df = _get_branch_with_bus_breaker_info(n, 'get_branches', node_breaker=self._node_breaker)

        # Get lines separately (lines connect to external network, transformers don't)
        self._lines_df = _get_branch_with_bus_breaker_info(n, 'get_lines', node_breaker=self._node_breaker)
        
        # Get buses with connected_component info to identify main component
        self._buses_df = n.get_buses(attributes=['voltage_level_id', 'connected_component'])
        
        # Pre-compute per-voltage-level data structures
        self._build_vl_topology_data()

        # Pre-compute which elements are disconnected from main network component
        self._build_disconnected_elements()

        # Build fast per-VL lookup tables (must run after both methods above so
        # that _vl_nodes is final and element groupings are consistent).
        self._build_fast_lookup_tables()
    
    def _build_vl_topology_data(self):
        """Build per-voltage-level topology structures for fast lookup."""
        self._vl_switches = defaultdict(list)  # vl_id -> list of (switch_id, node1, node2)
        self._vl_nodes = defaultdict(set)  # vl_id -> set of all nodes

        # switch_id -> voltage_level_id (reverse lookup)
        self._switch_to_vl = _by_id(self._switches_df, 'voltage_level_id')

        valid_sw = self._switches_df.dropna(subset=['bus_breaker_bus1_id', 'bus_breaker_bus2_id'])
        # switch_id -> is_open (initial state)
        self._vl_switch_states = _by_id(valid_sw, 'open')

        # The switches and the nodes of each voltage level, in one pass
        for switch_id, vl_id, b1, b2 in _rows(
                valid_sw, 'voltage_level_id', 'bus_breaker_bus1_id', 'bus_breaker_bus2_id'):
            self._vl_switches[vl_id].append((switch_id, b1, b2))
            self._vl_nodes[vl_id].update((b1, b2))

        # Element-to-node mappings (using bus_breaker_bus_id for bus-breaker topology)
        self._load_to_node = _by_id(self._loads_df, 'bus_breaker_bus_id')
        self._gen_to_node = _by_id(self._generators_df, 'bus_breaker_bus_id')
        self._shunt_to_node = _by_id(self._shunts_df, 'bus_breaker_bus_id')

        # Branch terminals to nodes (using bus_breaker_bus1/2_id)
        self._branch_or_to_node = _by_id(self._branches_df, 'bus_breaker_bus1_id')
        self._branch_ex_to_node = _by_id(self._branches_df, 'bus_breaker_bus2_id')

        # Element-to-VL mappings for filtering
        self._load_to_vl = _by_id(self._loads_df, 'voltage_level_id')
        self._gen_to_vl = _by_id(self._generators_df, 'voltage_level_id')
        self._shunt_to_vl = _by_id(self._shunts_df, 'voltage_level_id')

        # Branch terminal to VL mappings
        self._branch_or_to_vl = _by_id(self._branches_df, 'voltage_level1_id')
        self._branch_ex_to_vl = _by_id(self._branches_df, 'voltage_level2_id')

        # Line terminal to node and VL mappings (lines only, not transformers)
        # Lines are what connect a substation to the external network
        self._line_or_to_node = _by_id(self._lines_df, 'bus_breaker_bus1_id')
        self._line_ex_to_node = _by_id(self._lines_df, 'bus_breaker_bus2_id')
        self._line_or_to_vl = _by_id(self._lines_df, 'voltage_level1_id')
        self._line_ex_to_vl = _by_id(self._lines_df, 'voltage_level2_id')

        # Determine which VLs have lines (are connected to external network)
        self._vls_with_lines: Set[str] = {
            vl for vls in (self._line_or_to_vl, self._line_ex_to_vl) for vl in vls.values() if vl
        }

        # Build transformer connectivity: which nodes connect to which other VLs
        # transformer_id -> (node_in_vl1, vl1, node_in_vl2, vl2)
        # A branch is a transformer if it connects two different voltage levels
        # (lines also connect different VLs but they go to other substations)
        self._transformers = {
            branch_id: (node1, vl1, node2, vl2)
            for branch_id, node1, vl1, node2, vl2 in _rows(
                self._branches_df, 'bus_breaker_bus1_id', 'voltage_level1_id',
                'bus_breaker_bus2_id', 'voltage_level2_id')
            if branch_id not in self._line_or_to_vl and vl1 and vl2 and node1 and node2
        }

    def _build_fast_lookup_tables(self):
        """
        Build per-VL lookup tables that make per-action content computation fast.

        Must be called AFTER both _build_vl_topology_data and _build_disconnected_elements
        so that _vl_nodes contains the final, complete node sets.

        Creates:
        - _vl_branches_or / _vl_branches_ex: branch IDs grouped by the VL of each terminal
        - _vl_loads / _vl_generators / _vl_shunts: element IDs grouped by VL
        - _vl_node_to_idx / _vl_idx_to_node: stable int ↔ str mappings per VL
        - _vl_switches_int: per-VL switch list with pre-resolved integer indices
        - _vl_initial_parent / _vl_initial_rank: pre-computed UF state from base switch config
        """
        # --- Element groupings by VL (avoids iterrows over full DataFrames per action) ---
        self._vl_branches_or: Dict[str, List[str]] = defaultdict(list)
        self._vl_branches_ex: Dict[str, List[str]] = defaultdict(list)
        self._vl_loads: Dict[str, List[str]] = defaultdict(list)
        self._vl_generators: Dict[str, List[str]] = defaultdict(list)
        self._vl_shunts: Dict[str, List[str]] = defaultdict(list)

        for branch_id, vl1, vl2 in _rows(self._branches_df, 'voltage_level1_id', 'voltage_level2_id'):
            if vl1:
                self._vl_branches_or[vl1].append(branch_id)
            if vl2:
                self._vl_branches_ex[vl2].append(branch_id)

        for load_id, vl in self._load_to_vl.items():
            if vl:
                self._vl_loads[vl].append(load_id)

        for gen_id, vl in self._gen_to_vl.items():
            if vl:
                self._vl_generators[vl].append(gen_id)

        for shunt_id, vl in self._shunt_to_vl.items():
            if vl:
                self._vl_shunts[vl].append(shunt_id)

        # --- Integer mappings + pre-computed initial UF state per VL ---
        self._vl_node_to_idx: Dict[str, Dict[str, int]] = {}
        self._vl_idx_to_node: Dict[str, List[str]] = {}
        self._vl_switches_int: Dict[str, List[Tuple[str, int, int]]] = {}
        self._vl_initial_parent: Dict[str, List[int]] = {}
        self._vl_initial_rank: Dict[str, List[int]] = {}

        for vl_id, nodes in self._vl_nodes.items():
            node_list = sorted(nodes)  # stable ordering
            node_to_idx = {n: i for i, n in enumerate(node_list)}
            self._vl_node_to_idx[vl_id] = node_to_idx
            self._vl_idx_to_node[vl_id] = node_list

            # Resolve switch node strings to integer indices once
            switches_int: List[Tuple[str, int, int]] = []
            for switch_id, node1, node2 in self._vl_switches.get(vl_id, []):
                idx1 = node_to_idx.get(node1)
                idx2 = node_to_idx.get(node2)
                if idx1 is not None and idx2 is not None:
                    switches_int.append((switch_id, idx1, idx2))
            self._vl_switches_int[vl_id] = switches_int

            # Run UF once for the base switch configuration
            n_nodes = len(node_list)
            uf = _IntUnionFind(n_nodes)
            for switch_id, idx1, idx2 in switches_int:
                if not self._vl_switch_states.get(switch_id, True):  # False = closed
                    uf.union(idx1, idx2)
            self._vl_initial_parent[vl_id] = list(uf.parent)
            self._vl_initial_rank[vl_id] = list(uf.rank)

    def _build_disconnected_elements(self):
        """
        Identify elements that are disconnected from the main network component.
        
        Uses pypowsybl's connected_component attribute from buses. Elements connected
        to buses with connected_component > 0 are not in the main island.
        """
        # Get buses in main component (connected_component == 0)
        main_component_buses = set(self._buses_df[self._buses_df['connected_component'] == 0].index)
        
        # Get bus_id for elements (using bus-view, not bus-breaker)
        # We need to reload with bus_id to check against buses DataFrame
        loads_with_bus = self.network.get_loads(attributes=['bus_id', 'voltage_level_id'])
        gens_with_bus = self.network.get_generators(attributes=['bus_id', 'voltage_level_id'])
        shunts_with_bus = self.network.get_shunt_compensators(attributes=['bus_id', 'voltage_level_id'])
        branches_with_bus = self.network.get_branches(attributes=['bus1_id', 'bus2_id', 'voltage_level1_id', 'voltage_level2_id'])
        
        # Elements not in main component (their bus_id is not in main_component_buses)
        self._disconnected_loads: Set[str] = set()
        self._disconnected_generators: Set[str] = set()
        self._disconnected_shunts: Set[str] = set()
        self._disconnected_branches_or: Set[str] = set()  # Branch OR side disconnected
        self._disconnected_branches_ex: Set[str] = set()  # Branch EX side disconnected
        
        def _disconnected_set(df, col):
            s = df[col]
            return set(df.index[s.isna() | ~s.isin(main_component_buses)].tolist())

        self._disconnected_loads = _disconnected_set(loads_with_bus, 'bus_id')
        self._disconnected_generators = _disconnected_set(gens_with_bus, 'bus_id')
        self._disconnected_shunts = _disconnected_set(shunts_with_bus, 'bus_id')
        self._disconnected_branches_or = _disconnected_set(branches_with_bus, 'bus1_id')
        self._disconnected_branches_ex = _disconnected_set(branches_with_bus, 'bus2_id')

        # Also add element connection nodes to _vl_nodes
        # This is critical: elements may be connected to nodes not in switch topology
        for df, node_column, vl_column in (
            (self._loads_df, 'bus_breaker_bus_id', 'voltage_level_id'),
            (self._generators_df, 'bus_breaker_bus_id', 'voltage_level_id'),
            (self._shunts_df, 'bus_breaker_bus_id', 'voltage_level_id'),
            (self._branches_df, 'bus_breaker_bus1_id', 'voltage_level1_id'),
            (self._branches_df, 'bus_breaker_bus2_id', 'voltage_level2_id'),
        ):
            for _, node, vl in _rows(df[df[node_column].notna()], node_column, vl_column):
                if vl:
                    self._vl_nodes[vl].add(node)

    def compute_bus_assignments(
        self,
        switch_changes: Dict[str, bool],
        impacted_vl_ids: Set[str]
    ) -> Dict[str, Dict[str, int]]:
        """
        Compute bus assignments after applying switch changes.

        Uses integer-indexed Union-Find with a pre-computed initial state to
        avoid rebuilding from scratch when all changed switches are being closed
        (the common reconnection case).  For opening operations the UF is rebuilt
        from scratch using faster integer arrays.

        Parameters
        ----------
        switch_changes : Dict[str, bool]
            Mapping from switch_id to new open state (True=open, False=closed).
        impacted_vl_ids : Set[str]
            Set of voltage level IDs where topology needs to be recomputed.

        Returns
        -------
        Dict[str, Dict[str, int]]
            Nested dict: {vl_id: {node_id: bus_number}}
            Bus number is -1 for isolated nodes.
        """
        result = {}

        for vl_id in impacted_vl_ids:
            node_to_idx = self._vl_node_to_idx.get(vl_id)
            if not node_to_idx:
                result[vl_id] = {}
                continue

            switches_int = self._vl_switches_int.get(vl_id, [])
            initial_parent = self._vl_initial_parent.get(vl_id)
            initial_rank = self._vl_initial_rank.get(vl_id)

            # Can we reuse the cached initial state?
            # Yes iff no changed switch is going from closed→open (UF has no undo).
            can_use_cache = initial_parent is not None
            if can_use_cache and switch_changes:
                for switch_id, _, _ in switches_int:
                    if switch_id in switch_changes:
                        was_closed = not self._vl_switch_states.get(switch_id, True)
                        now_open = switch_changes[switch_id]
                        if was_closed and now_open:
                            can_use_cache = False
                            break

            if can_use_cache:
                # Start from cached base state; only apply newly closed switches.
                uf = _IntUnionFind.from_state(initial_parent, initial_rank)
                for switch_id, idx1, idx2 in switches_int:
                    if switch_id in switch_changes and not switch_changes[switch_id]:
                        uf.union(idx1, idx2)
            else:
                # Rebuild from scratch (opening a switch breaks the cached state).
                uf = _IntUnionFind(len(node_to_idx))
                for switch_id, idx1, idx2 in switches_int:
                    is_open = switch_changes.get(switch_id,
                                                 self._vl_switch_states.get(switch_id, True))
                    if not is_open:
                        uf.union(idx1, idx2)

            # Determine which components are non-isolated (>1 node connected together).
            root_list = uf.roots()
            comp_count: Dict[int, int] = {}
            for r in root_list:
                comp_count[r] = comp_count.get(r, 0) + 1

            idx_to_node = self._vl_idx_to_node[vl_id]
            node_bus: Dict[str, int] = {}
            for idx, node_id in enumerate(idx_to_node):
                r = root_list[idx]
                node_bus[node_id] = r if comp_count[r] > 1 else -1

            result[vl_id] = node_bus

        return result
    
    def get_element_bus_assignments(
        self,
        node_to_bus: Dict[str, Dict[str, int]],
        impacted_vl_ids: Set[str]
    ) -> dict:
        """
        Convert node-to-bus mappings to element-to-bus mappings.

        Bus numbers are reindexed to sequential integers starting at 1 per VL.
        Uses pre-grouped per-VL element lists built in _build_fast_lookup_tables
        so the iteration is O(elements_in_impacted_VLs) instead of O(all_elements).

        Parameters
        ----------
        node_to_bus : Dict[str, Dict[str, int]]
            Mapping from voltage_level_id to (node_id -> bus_number).
        impacted_vl_ids : Set[str]
            Set of impacted voltage level IDs.

        Returns
        -------
        dict
            The set_bus dictionary for Grid2Op format.
        """
        lines_or_id: Dict[str, int] = {}
        lines_ex_id: Dict[str, int] = {}
        loads_id: Dict[str, int] = {}
        generators_id: Dict[str, int] = {}
        shunts_id: Dict[str, int] = {}

        for vl_id in impacted_vl_ids:
            vl_map = node_to_bus.get(vl_id)
            if not vl_map:
                continue

            # Collect all non-negative raw bus values to build a per-VL reindex map.
            # All element types share the same reindexing so bus numbers are
            # consistent across types within a VL.  Bus 0 is a valid Union-Find
            # root and must be remapped to grid2op bus 1.
            raw_buses: set = set()
            for branch_id in self._vl_branches_or.get(vl_id, []):
                bus = vl_map.get(self._branch_or_to_node.get(branch_id))
                if bus is not None and bus >= 0:
                    raw_buses.add(bus)
            for branch_id in self._vl_branches_ex.get(vl_id, []):
                bus = vl_map.get(self._branch_ex_to_node.get(branch_id))
                if bus is not None and bus >= 0:
                    raw_buses.add(bus)
            for load_id in self._vl_loads.get(vl_id, []):
                bus = vl_map.get(self._load_to_node.get(load_id))
                if bus is not None and bus >= 0:
                    raw_buses.add(bus)
            for gen_id in self._vl_generators.get(vl_id, []):
                bus = vl_map.get(self._gen_to_node.get(gen_id))
                if bus is not None and bus >= 0:
                    raw_buses.add(bus)
            for shunt_id in self._vl_shunts.get(vl_id, []):
                bus = vl_map.get(self._shunt_to_node.get(shunt_id))
                if bus is not None and bus >= 0:
                    raw_buses.add(bus)

            # Remap raw Union-Find roots (0-based) to grid2op buses (1-based).
            # Bus 0 → 1, bus N → N+1.  Negative values (-1) mean disconnected.
            bus_remap: Dict[int, int] = {
                old: new for new, old in enumerate(sorted(raw_buses), start=1)
            }

            def _assign(out: Dict[str, int], element_ids: List[str],
                        node_map: Dict[str, str]) -> None:
                for eid in element_ids:
                    node = node_map.get(eid)
                    if node:
                        raw = vl_map.get(node)
                        if raw is not None:
                            out[eid] = bus_remap.get(raw, raw) if raw >= 0 else raw
                        else:
                            out[eid] = -1

            _assign(lines_or_id, self._vl_branches_or.get(vl_id, []),
                    self._branch_or_to_node)
            _assign(lines_ex_id, self._vl_branches_ex.get(vl_id, []),
                    self._branch_ex_to_node)
            _assign(loads_id, self._vl_loads.get(vl_id, []), self._load_to_node)
            _assign(generators_id, self._vl_generators.get(vl_id, []),
                    self._gen_to_node)
            _assign(shunts_id, self._vl_shunts.get(vl_id, []), self._shunt_to_node)

        return {
            'lines_or_id': lines_or_id,
            'lines_ex_id': lines_ex_id,
            'loads_id': loads_id,
            'generators_id': generators_id,
            'shunts_id': shunts_id,
        }


# =============================================================================
# Helper functions for DataFrame processing (kept for compatibility)
# =============================================================================

def add_local_num(df: pd.DataFrame, buses: pd.DataFrame, bus_id_attr: str,
                  voltage_level_id_attr: str, local_num_attr: str) -> pd.DataFrame:
    """Add local bus number to a DataFrame by merging with buses."""
    df = df.merge(buses, left_on=bus_id_attr, right_index=True, how='left')
    df[voltage_level_id_attr] = df[voltage_level_id_attr].fillna('')
    df[local_num_attr] = df[local_num_attr].fillna(-1).astype(int)
    return df


def add_injection_local_num(inj_df: pd.DataFrame, buses: pd.DataFrame) -> pd.DataFrame:
    """Add local bus number to injection DataFrame."""
    return add_local_num(inj_df, buses, 'bus_id', 'voltage_level_id', 'local_num')


def add_branch_local_num(branches: pd.DataFrame, buses: pd.DataFrame) -> pd.DataFrame:
    """Add local bus numbers for both ends of branches."""
    buses_bus1 = buses.rename(columns=lambda x: x + '_bus1')
    buses_bus2 = buses.rename(columns=lambda x: x + '_bus2')
    branches_with_num = add_local_num(branches, buses_bus1, 'bus1_id',
                                      'voltage_level1_id', 'local_num_bus1')
    branches_with_num = add_local_num(branches_with_num, buses_bus2, 'bus2_id',
                                      'voltage_level2_id', 'local_num_bus2')
    return branches_with_num


def check_connectivity(buses: DataFrame, loads: DataFrame, generators: DataFrame,
                       shunts: DataFrame, action_id: str):
    """Check if action breaks network connectivity and emit warnings if so."""
    buses_out_of_cc = buses['connected_component'] >= 1
    if buses_out_of_cc.any():
        warnings.warn(f"Action {action_id} break connectivity, some buses "
                      f"{list(buses[buses_out_of_cc].index)} are out of main component")


# =============================================================================
# Core conversion functions - NO VARIANT CLONING
# =============================================================================

def convert_to_grid2op_action(
    n: Network, 
    action: repas.Action, 
    topology_cache: Optional[NetworkTopologyCache] = None,
    verbose: bool = False
) -> dict:
    """
    Convert a REPAS action to Grid2Op format WITHOUT cloning variants.
    
    This optimized version uses analytical topology computation via Union-Find
    instead of modifying the pypowsybl network. This avoids the expensive
    clone_variant/remove_variant operations.
    
    Parameters
    ----------
    n : Network
        The pypowsybl network object.
    action : repas.Action
        The REPAS action to convert.
    topology_cache : NetworkTopologyCache, optional
        Pre-built topology cache. If None, one will be created.
        For batch processing, pass a shared cache for better performance.
    verbose : bool, optional
        If True, print action ID during processing (default: False).
        
    Returns
    -------
    dict
        The converted action in Grid2Op format.
    """
    if verbose:
        print(f"Converting action: {action._id}")
    
    # Build or use provided cache
    if topology_cache is None:
        topology_cache = NetworkTopologyCache(n)
    
    result = {"description": action._description}
    
    # Flatten all switch changes into a single dict (with full IDs for topology computation)
    switch_changes_full = {}
    for vl_id, switches in action._switches_by_voltage_level.items():
        switch_changes_full.update(switches)
    
    # Get impacted voltage levels
    impacted_vl_ids = set(action._switches_by_voltage_level.keys())
    
    # Compute bus assignments analytically (no network modification!)
    node_to_bus = topology_cache.compute_bus_assignments(switch_changes_full, impacted_vl_ids)
    
    # Convert to element-level bus assignments
    set_bus = topology_cache.get_element_bus_assignments(node_to_bus, impacted_vl_ids)
    
    # Content only contains set_bus
    result['content'] = {
        'set_bus': set_bus
    }
    
    # Switches are stored at the top level (full switch IDs for pypowsybl backend)
    result['switches'] = switch_changes_full
    
    return result


def convert_to_grid2op_action_batch(
    n: Network, 
    actions: List[repas.Action],
    verbose: bool = False
) -> List[dict]:
    """
    Convert multiple REPAS actions to Grid2Op format efficiently.
    
    This batch version:
    1. Builds a single topology cache (expensive, but done once)
    2. Processes all actions using analytical computation (cheap, no variants)
    
    Parameters
    ----------
    n : Network
        The pypowsybl network object.
    actions : List[repas.Action]
        List of REPAS actions to convert.
    verbose : bool, optional
        If True, print progress information (default: False).
        
    Returns
    -------
    List[dict]
        List of converted actions in Grid2Op format (same order as input).
    """
    if not actions:
        return []
    
    # Build topology cache once for all actions
    if verbose:
        print("Building topology cache...")
    topology_cache = NetworkTopologyCache(n)
    
    results = []
    for i, action in enumerate(actions):
        if verbose and (i + 1) % 50 == 0:
            print(f"Converting action {i + 1}/{len(actions)}")
        
        result = convert_to_grid2op_action(n, action, topology_cache, verbose=False)
        results.append(result)
    
    return results


# =============================================================================
# Legacy function with variant cloning (for comparison/fallback)
# =============================================================================

def convert_to_grid2op_action_with_variant(
    n: Network, 
    action: repas.Action, 
    verbose: bool = False
) -> dict:
    """
    Convert a REPAS action to Grid2Op format using variant cloning.
    
    This is the original implementation kept for comparison and as a fallback.
    It is slower than the analytical version but guaranteed to be accurate.
    
    Parameters
    ----------
    n : Network
        The pypowsybl network object.
    action : repas.Action
        The REPAS action to convert.
    verbose : bool, optional
        If True, print action ID during processing (default: False).
        
    Returns
    -------
    dict
        The converted action in Grid2Op format.
    """
    if verbose:
        print(f"Converting action (with variant): {action._id}")
    
    result = {"description": action._description}
    
    # Create switches dict with full IDs (as expected by pypowsybl)
    # Flatten all switches from all voltage levels into a single dict
    switches_full = {}
    for vl_id, switches in action._switches_by_voltage_level.items():
        switches_full.update(switches)
    
    # Apply topology on a variant
    n.clone_variant("InitialState", action._id, True)
    n.set_working_variant(action._id)
    
    try:
        # Apply all switches in batch per voltage level
        for voltage_level_id, switches in action._switches_by_voltage_level.items():
            switch_ids = list(switches.keys())
            open_values = list(switches.values())
            n.update_switches(id=switch_ids, open=open_values)
        
        # Get updated bus topology with local numbering
        buses = n.get_buses(attributes=['voltage_level_id', 'connected_component'])
        buses['local_num'] = buses.groupby('voltage_level_id').cumcount() + 1
        
        # Fetch network elements
        loads = add_injection_local_num(n.get_loads(attributes=['bus_id']), buses)
        generators = add_injection_local_num(n.get_generators(attributes=['bus_id']), buses)
        shunts = add_injection_local_num(n.get_shunt_compensators(attributes=['bus_id']), buses)
        branches = add_branch_local_num(
            n.get_branches(attributes=['bus1_id', 'voltage_level1_id', 'bus2_id', 'voltage_level2_id']),
            buses
        )
        
        # Convert to set for O(1) lookup
        impacted_vl_ids = set(action._switches_by_voltage_level.keys())
        
        # Vectorized filtering
        or_mask = branches['voltage_level1_id'].isin(impacted_vl_ids)
        ex_mask = branches['voltage_level2_id'].isin(impacted_vl_ids)
        
        lines_or_id = branches.loc[or_mask, 'local_num_bus1'].to_dict()
        lines_ex_id = branches.loc[ex_mask, 'local_num_bus2'].to_dict()
        
        loads_mask = loads['voltage_level_id'].isin(impacted_vl_ids)
        loads_id = loads.loc[loads_mask, 'local_num'].to_dict()
        
        generators_mask = generators['voltage_level_id'].isin(impacted_vl_ids)
        generators_id = generators.loc[generators_mask, 'local_num'].to_dict()
        
        shunts_mask = shunts['voltage_level_id'].isin(impacted_vl_ids)
        shunts_id = shunts.loc[shunts_mask, 'local_num'].to_dict()
        
        # Content only contains set_bus
        result['content'] = {
            'set_bus': {
                'lines_or_id': lines_or_id,
                'lines_ex_id': lines_ex_id,
                'loads_id': loads_id,
                'generators_id': generators_id,
                'shunts_id': shunts_id
            }
        }
        
        # Switches are stored at the top level
        result['switches'] = switches_full
        
    finally:
        n.set_working_variant("InitialState")
        n.remove_variant(action._id)
    
    return result


# =============================================================================
# Disconnection/Reconnection action generation
# =============================================================================

def create_dict_disco_reco_lines_disco(
    net: Network,
    filter_voltage_levels: List[float] = [400, 24., 15., 20., 33., 10.],
    verbose: bool = False
) -> Dict[str, dict]:
    """
    Create disconnection and reconnection actions for lines not at filtered voltage levels.
    
    Parameters
    ----------
    net : Network
        The pypowsybl network object.
    filter_voltage_levels : List[float]
        Voltage levels to exclude from action generation.
    verbose : bool
        If True, print filtered lines.
        
    Returns
    -------
    Dict[str, dict]
        Dictionary of disco/reco actions.
    """
    if filter_voltage_levels is None:
        filter_voltage_levels = [400, 24., 15., 20., 33., 10.]
        
    dict_extra_disco_reco_actions = {}
    
    branches_df = net.get_branches()[["voltage_level1_id", "voltage_level2_id"]]
    vl_df = net.get_voltage_levels()
    
    branches_df["voltage_level2"] = vl_df.loc[branches_df["voltage_level2_id"], "nominal_v"].values
    branches_df["voltage_level1"] = vl_df.loc[branches_df["voltage_level1_id"], "nominal_v"].values
    
    filter_set = set(filter_voltage_levels)
    mask = (~branches_df["voltage_level1"].isin(filter_set)) & \
           (~branches_df["voltage_level2"].isin(filter_set))
    
    eligible_lines = branches_df[mask].index
    filtered_lines = branches_df[~mask].index
    
    if verbose:
        for line in filtered_lines:
            print(f"line filtered through voltage level: {line}")
    
    for line in eligible_lines:
        dict_key = f"disco_{line}"
        description = f"deconnection de l'ouvrage {line}"
        content = {'set_bus': {'lines_or_id': {line: -1}, 'lines_ex_id': {line: -1}}}
        dict_extra_disco_reco_actions[dict_key] = {
            "description": description,
            "description_unitaire": description,
            "content": content
        }
        
        dict_key = f"reco_{line}"
        description = f"reconnection de l'ouvrage {line} aux noeuds 1 a chaque extremite"
        content = {'set_bus': {'lines_or_id': {line: 1}, 'lines_ex_id': {line: 1}}}
        dict_extra_disco_reco_actions[dict_key] = {
            "description": description,
            "content": content
        }
    
    return dict_extra_disco_reco_actions


# =============================================================================
# Description generation
# =============================================================================

def get_all_switch_descriptions(switches_by_voltage_level: Dict[str, Dict[str, bool]]) -> str:
    """
    Generate a human-readable description for all switches in an action.

    Parameters
    ----------
    switches_by_voltage_level : Dict[str, Dict[str, bool]]
        Dictionary mapping voltage level to switch states.

    Returns
    -------
    str
        Description with "et" between actions and substation name at the end.
    """
    descriptions = []
    voltage_level = None

    for vl, switches in switches_by_voltage_level.items():
        voltage_level = vl
        for switch_name, switch_value in switches.items():
            action_type = "Ouverture" if switch_value else "Fermeture"
            descriptions.append(f"{action_type} {switch_name}")

    if descriptions:
        actions_str = " et ".join(descriptions)
        return f"{actions_str} dans le poste {voltage_level}"
    return ""


# =============================================================================
# High-level conversion functions
# =============================================================================

def convert_repas_actions_to_grid2op_actions(
    n: Network, 
    actions: List[repas.Action],
    use_batch: bool = True,
    use_analytical: bool = True,
    verbose: bool = False
) -> Dict[str, dict]:
    """
    Convert a list of REPAS actions to Grid2Op format.
    
    Parameters
    ----------
    n : Network
        The pypowsybl network object.
    actions : List[repas.Action]
        List of REPAS actions to convert.
    use_batch : bool, optional
        If True, use batch processing for better performance (default: True).
    use_analytical : bool, optional
        If True, use analytical topology computation without variant cloning.
        Set to False to use the legacy variant-based approach (default: True).
    verbose : bool, optional
        If True, print progress information (default: False).
        
    Returns
    -------
    Dict[str, dict]
        Dictionary mapping action keys to converted actions.
    """
    if not actions:
        return {}
    
    result = {}
    
    if use_batch and len(actions) > 1:
        if use_analytical:
            converted_list = convert_to_grid2op_action_batch(n, actions, verbose=verbose)
        else:
            # Legacy batch with variants
            converted_list = []
            for action in actions:
                converted_list.append(
                    convert_to_grid2op_action_with_variant(n, action, verbose=verbose)
                )
        
        for action, g2o_action in zip(actions, converted_list):
            if g2o_action is not None:
                # Use action._id directly if it already contains the voltage level or atomization suffix
                if action._switches_by_voltage_level:
                    vl = next(iter(action._switches_by_voltage_level))
                    if vl in action._id:
                        action_key = action._id
                    else:
                        action_key = action._id + "_" + vl
                    
                    g2o_action["description_unitaire"] = get_all_switch_descriptions(
                        action._switches_by_voltage_level
                    )
                    
                    voltage_levels = list(action._switches_by_voltage_level.keys())
                    if len(voltage_levels) == 1:
                        g2o_action["VoltageLevelId"] = voltage_levels[0]
                else:
                    # PST only action or other non-switch action
                    action_key = action._id
                    g2o_action["description_unitaire"] = action._description
                    if hasattr(action, '_pst_by_id') and action._pst_by_id:
                        pst_id = next(iter(action._pst_by_id))
                        g2o_action["description_unitaire"] = f"Variation de slot pour le PST {pst_id}"
                
                # Preserve pst_tap info if present
                if hasattr(action, '_pst_by_id') and action._pst_by_id:
                    g2o_action["pst_tap"] = action._pst_by_id

                result[action_key] = g2o_action
    else:
        convert_fn = convert_to_grid2op_action if use_analytical else convert_to_grid2op_action_with_variant
        
        for action in actions:
            g2o_action = convert_fn(n, action, verbose=verbose)
            if g2o_action is not None:
                # Use action._id directly if it already contains the voltage level or atomization suffix
                if action._switches_by_voltage_level:
                    vl = next(iter(action._switches_by_voltage_level))
                    if vl in action._id:
                        action_key = action._id
                    else:
                        action_key = action._id + "_" + vl
    
                    g2o_action["description_unitaire"] = get_all_switch_descriptions(
                        action._switches_by_voltage_level
                    )
                    
                    voltage_levels = list(action._switches_by_voltage_level.keys())
                    if len(voltage_levels) == 1:
                        g2o_action["VoltageLevelId"] = voltage_levels[0]
                else:
                    # PST only action or other non-switch action
                    action_key = action._id
                    g2o_action["description_unitaire"] = action._description
                    if hasattr(action, '_pst_by_id') and action._pst_by_id:
                        pst_id = next(iter(action._pst_by_id))
                        g2o_action["description_unitaire"] = f"Variation de slot pour le PST {pst_id}"

                # Preserve pst_tap info if present
                if hasattr(action, '_pst_by_id') and action._pst_by_id:
                    g2o_action["pst_tap"] = action._pst_by_id

                result[action_key] = g2o_action

    return result


def convert_to_grid2op_actions(
    n: Network, 
    actions: Dict[str, List[repas.Action]],
    verbose: bool = False
) -> Dict[str, Dict[str, dict]]:
    """
    Convert actions organized by contingency to Grid2Op format.
    
    Parameters
    ----------
    n : Network
        The pypowsybl network object.
    actions : Dict[str, List[repas.Action]]
        Dictionary mapping contingency names to lists of actions.
    verbose : bool, optional
        If True, print progress information (default: False).
        
    Returns
    -------
    Dict[str, Dict[str, dict]]
        Dictionary mapping contingency names to converted action dictionaries.
    """
    result = {}
    for contingency, action_list in actions.items():
        if verbose:
            print(f"Converting actions for contingency: {contingency}")
        result[contingency] = convert_repas_actions_to_grid2op_actions(
            n, action_list, use_batch=True,  verbose=verbose, use_analytical=True,#set to true to avoid network clonging variants
        )
    return result
