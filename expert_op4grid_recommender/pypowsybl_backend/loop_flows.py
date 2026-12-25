# expert_op4grid_recommender/pypowsybl_backend/loop_flows.py
"""
Flows of the transformers whose two ends are on the same node.

Closing a coupler in parallel with a phase shifter puts both ends of the phase
shifter on one node. OpenLoadFlow then leaves it out of its equations and gives
it no flow (NaN), which reads as 0 % of its limit: the action seemed to relieve
it. The coupler short-circuits it instead: its ratio and its phase shift drive a
current around the loop, which its impedance alone limits.

This current depends on the voltage of the node only, which the load flow gives.
The function below computes it and writes the flows on the network, where the
observations, the diagrams and the tables read them.

What the loop consumes, mostly reactive power, is not returned to the load flow.
The voltage it would pull down stays a little high, and so does the current.
"""

from typing import Any, List

import numpy as np
import pandas as pd


def complete_loop_flows(network: Any, dc: bool = False) -> List[str]:
    """Give their flows to the transformers with both ends on one node.

    To be called after a load flow that converged, on the variant it solved.
    Every flow the load flow computed is left as it is. A line in this position
    is left without flow: nothing drives a current through it.

    Args:
        network: The pypowsybl network
        dc: Whether the load flow was a DC one, which gives active power only

    Returns:
        The transformers given a flow, none in most states.
    """
    ends = network.get_2_windings_transformers(attributes=['bus1_id', 'bus2_id', 'p1'])
    on_one_node = (ends['bus1_id'] != '') & (ends['bus1_id'] == ends['bus2_id']) & ends['p1'].isna()
    if not on_one_node.any():
        return []

    ids = list(ends.index[on_one_node])
    trafos = network.get_2_windings_transformers(id=ids, attributes=[
        'voltage_level1_id', 'bus1_id', 'rho', 'alpha',
        'r_at_current_tap', 'x_at_current_tap', 'g_at_current_tap', 'b_at_current_tap'])
    alpha, x = np.radians(trafos['alpha']), trafos['x_at_current_tap']

    with np.errstate(divide='ignore', invalid='ignore'):
        if dc:
            nominal_v = network.get_voltage_levels(attributes=['nominal_v'])['nominal_v']
            p1 = trafos['voltage_level1_id'].map(nominal_v) ** 2 * trafos['rho'] * alpha / x
            flows = pd.DataFrame({'p1': p1, 'p2': -p1})
        else:
            # powsybl's model: the ideal transformer at end 1, then the impedance
            # between two halves of the shunt admittance (kV, ohm, S -> MVA)
            v2 = trafos['bus1_id'].map(network.get_buses(attributes=['v_mag'])['v_mag'])
            v1 = trafos['rho'] * np.exp(1j * alpha) * v2
            half_shunt = (trafos['g_at_current_tap'] + 1j * trafos['b_at_current_tap']) / 2
            series = (v1 - v2) / (trafos['r_at_current_tap'] + 1j * x)
            s1 = v1 * np.conj(half_shunt * v1 + series)
            s2 = v2 * np.conj(half_shunt * v2 - series)
            flows = pd.DataFrame({'p1': np.real(s1), 'q1': np.imag(s1),
                                  'p2': np.real(s2), 'q2': np.imag(s2)}, index=trafos.index)

    # No voltage on the node, or no impedance to limit the current: still no flow
    flows = flows[np.isfinite(flows).all(axis=1)]
    if not flows.empty:
        network.update_2_windings_transformers(flows)
    return list(flows.index)
