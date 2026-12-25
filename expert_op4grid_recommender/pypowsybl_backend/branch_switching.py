# expert_op4grid_recommender/pypowsybl_backend/branch_switching.py
"""
Taking a branch out of service, or putting it back, whatever its switches.

``network.update_lines(connected1=False)`` only operates breakers, and only
those the grid does not mark as fictitious. At an end without one (a tap, a
foreign substation, a load break switch), it changes nothing and says nothing:
the branch stayed in service after its "opening". Closing has the same limit: an
end held open by a disconnector stays open.

The functions below ask pypowsybl first, then operate the switches themselves
where it did nothing.
"""

import heapq
from typing import Any, Iterable, List

_ENDS = ['voltage_level1_id', 'voltage_level2_id', 'connected1', 'connected2']


def open_branches(network: Any, lines: Iterable[str] = (), trafos: Iterable[str] = ()) -> List[str]:
    """Take branches out of service in the working variant.

    A branch open at one end is out of service: its other end is left as it is
    (a tap, for instance, keeps the line energised).

    Returns:
        The branches that could not be opened.
    """
    return _operate(network, lines, trafos, connected=False)


def close_branches(network: Any, lines: Iterable[str] = (), trafos: Iterable[str] = ()) -> List[str]:
    """Put branches back in service, at both ends, in the working variant.

    Returns:
        The branches that could not be closed at both ends.
    """
    return _operate(network, lines, trafos, connected=True)


def _operate(network: Any, lines: Iterable[str], trafos: Iterable[str], connected: bool) -> List[str]:
    failed = []
    for ids, read, update in (
        (list(dict.fromkeys(lines)), network.get_lines, network.update_lines),
        (list(dict.fromkeys(trafos)), network.get_2_windings_transformers,
         network.update_2_windings_transformers),
    ):
        if not ids:
            continue
        update(id=ids, connected1=[connected] * len(ids), connected2=[connected] * len(ids))
        for branch_id, end in read(id=ids, attributes=_ENDS).iterrows():
            voltage_levels = list(dict.fromkeys([end['voltage_level1_id'], end['voltage_level2_id']]))
            if connected and not (end['connected1'] and end['connected2']):
                for voltage_level_id in voltage_levels:
                    _close_to_a_busbar(network, voltage_level_id, branch_id)
            elif not connected and end['connected1'] and end['connected2']:
                for voltage_level_id in voltage_levels:
                    _open_around(network, voltage_level_id, branch_id)
            else:
                continue
            now = read(id=[branch_id], attributes=_ENDS).iloc[0]
            if (now['connected1'] and now['connected2']) != connected:
                failed.append(branch_id)
                print(f"Warning: branch {branch_id} could not be "
                      f"{'closed at both ends' if connected else 'opened'}")
    return failed


def _links(topology: Any) -> dict:
    """``{node: [(neighbour, switch id or None, is open), ...]}`` of a voltage level."""
    links: dict = {node: [] for node in topology.nodes.index}
    switches, internal = topology.switches, topology.internal_connections
    edges = list(zip(switches['node1'], switches['node2'], switches.index, switches['open']))
    edges += [(a, b, None, False) for a, b in zip(internal['node1'], internal['node2'])]
    for a, b, switch_id, is_open in edges:
        links.setdefault(a, []).append((b, switch_id, is_open))
        links.setdefault(b, []).append((a, switch_id, is_open))
    return links


def _open_around(network: Any, voltage_level_id: str, branch_id: str) -> None:
    """Open the closed switches next to the branch in this voltage level."""
    topology = network.get_node_breaker_topology(voltage_level_id)
    links = _links(topology)
    todo = list(topology.nodes.index[topology.nodes['connectable_id'] == branch_id])
    seen, to_open = set(todo), set()
    while todo:
        for neighbour, switch_id, is_open in links[todo.pop()]:
            if switch_id is None and neighbour not in seen:
                seen.add(neighbour)
                todo.append(neighbour)
            elif switch_id is not None and not is_open:
                to_open.add(switch_id)
    if to_open:
        network.update_switches(id=sorted(to_open), open=[True] * len(to_open))


def _close_to_a_busbar(network: Any, voltage_level_id: str, branch_id: str) -> None:
    """Close the switches between the branch and the nearest busbar section: the
    way with the fewest switches to close, then the shortest."""
    topology = network.get_node_breaker_topology(voltage_level_id)
    links = _links(topology)
    nodes = topology.nodes
    busbars = set(nodes.index[nodes['connectable_type'] == 'BUSBAR_SECTION'])
    for start in nodes.index[nodes['connectable_id'] == branch_id]:
        ways, done = [(0, 0, start, ())], set()
        while ways:
            n_open, length, node, to_close = heapq.heappop(ways)
            if node in busbars:
                if to_close:
                    network.update_switches(id=list(to_close), open=[False] * len(to_close))
                break
            if node in done:
                continue
            done.add(node)
            for neighbour, switch_id, is_open in links[node]:
                if neighbour not in done:
                    heapq.heappush(ways, (n_open + is_open, length + 1, neighbour,
                                          to_close + ((switch_id,) if is_open else ())))
