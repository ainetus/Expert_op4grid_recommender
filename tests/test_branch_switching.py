"""Opening and closing a branch, whatever switches its ends have.

pypowsybl only operates breakers, and none that is marked fictitious (since
1.16): a branch between two disconnectors stayed in service after its opening.
"""

from pathlib import Path

import pandas as pd
import pypowsybl.network as pn
import pytest

from expert_op4grid_recommender.pypowsybl_backend import ActionSpace, NetworkManager
from expert_op4grid_recommender.pypowsybl_backend.branch_switching import (
    close_branches,
    open_branches,
)

SMALL_GRID = Path(__file__).resolve().parents[1] / "data" / "bare_env_small_grid_test" / "grid.xiidm"
ENDS = ["connected1", "connected2"]


def _ends(network, line_id="L"):
    row = network.get_lines(attributes=ENDS).loc[line_id]
    return bool(row["connected1"]), bool(row["connected2"])


def _two_busbars(kind, fictitious=False, is_open=False):
    """Two busbars joined by lines L and M. L has a single switch at each end, M
    a breaker. ``kind`` None: L is tied to its busbars without any switch."""
    n = pn.create_empty()
    n.create_substations(id=["S1", "S2"])
    n.create_voltage_levels(id=["V1", "V2"], substation_id=["S1", "S2"],
                            topology_kind=["NODE_BREAKER"] * 2, nominal_v=[225.0] * 2)
    n.create_busbar_sections(id=["B1", "B2"], voltage_level_id=["V1", "V2"], node=[0, 0])
    for v in "12":
        if kind is None:
            n.create_internal_connections(voltage_level_id=[f"V{v}"], node1=[0], node2=[1])
        else:
            n.create_switches(id=[f"L{v}"], voltage_level_id=[f"V{v}"], node1=[0], node2=[1],
                              kind=[kind], open=[is_open], fictitious=[fictitious])
        n.create_switches(id=[f"M{v}"], voltage_level_id=[f"V{v}"], node1=[0], node2=[2],
                          kind=["BREAKER"], open=[False])
    n.create_lines(id=["L", "M"], voltage_level1_id=["V1"] * 2, voltage_level2_id=["V2"] * 2,
                   node1=[1, 2], node2=[1, 2], r=[1.0] * 2, x=[10.0] * 2,
                   g1=[0.0] * 2, b1=[0.0] * 2, g2=[0.0] * 2, b2=[0.0] * 2)
    return n


@pytest.mark.parametrize("kind, fictitious", [
    ("BREAKER", False), ("BREAKER", True), ("DISCONNECTOR", False), ("DISCONNECTOR", True),
    ("LOAD_BREAK_SWITCH", False),
])
def test_a_line_opens_and_closes_with_the_switches_it_has(kind, fictitious):
    network = _two_busbars(kind, fictitious)

    assert open_branches(network, lines=["L"]) == []
    assert _ends(network) == (False, False)
    assert _ends(network, "M") == (True, True)

    assert close_branches(network, lines=["L"]) == []
    assert _ends(network) == (True, True)


def test_a_line_without_any_switch_is_reported(capsys):
    network = _two_busbars(None)

    assert open_branches(network, lines=["L", "M"]) == ["L"]
    assert _ends(network) == (True, True)
    assert _ends(network, "M") == (False, False)
    assert "branch L could not be opened" in capsys.readouterr().out


def test_a_line_opens_at_the_end_that_has_a_breaker_only():
    """Out of service is enough: the other end keeps its switches as they are."""
    network = _two_busbars("DISCONNECTOR")
    network.create_switches(id=["DJ"], voltage_level_id=["V1"], node1=[3], node2=[4], kind=["BREAKER"], open=[False])
    network.create_switches(id=["SA"], voltage_level_id=["V1"], node1=[0], node2=[3], kind=["DISCONNECTOR"], open=[False])
    network.create_lines(id=["N"], voltage_level1_id=["V1"], voltage_level2_id=["V2"], node1=[4], node2=[5],
                         r=[1.0], x=[10.0], g1=[0.0], b1=[0.0], g2=[0.0], b2=[0.0])
    network.create_switches(id=["SL"], voltage_level_id=["V2"], node1=[0], node2=[5], kind=["DISCONNECTOR"], open=[False])

    assert open_branches(network, lines=["N"]) == []

    assert _ends(network, "N") == (False, True)
    assert not network.get_switches().loc["SL", "open"]


def test_closing_takes_the_way_with_the_fewest_switches_to_close():
    network = _two_busbars("DISCONNECTOR", is_open=True)
    # Another busbar, reached through two open switches.
    network.create_busbar_sections(id=["B1b"], voltage_level_id=["V1"], node=[10])
    network.create_switches(id=["far1", "far2"], voltage_level_id=["V1"] * 2, node1=[1, 11], node2=[11, 10],
                            kind=["DISCONNECTOR"] * 2, open=[True] * 2)

    assert close_branches(network, lines=["L"]) == []

    switches = network.get_switches()["open"]
    assert not switches["L1"] and switches["far1"] and switches["far2"]


# --- On a real detailed grid ---------------------------------------------------


@pytest.fixture(scope="module")
def grid():
    return NetworkManager(network_path=SMALL_GRID)


@pytest.fixture
def nm(grid):
    grid.create_variant("switching")
    grid.set_working_variant("switching")
    yield grid
    grid.reset_to_base()
    grid.remove_variant("switching")


def _connections(network):
    """Which ends of every branch, load and generator are connected."""
    branches = pd.concat([network.get_lines(attributes=ENDS),
                          network.get_2_windings_transformers(attributes=ENDS)])
    injections = pd.concat([network.get_loads(attributes=["connected"]),
                            network.get_generators(attributes=["connected"])])
    return branches, injections


def _without_breaker(nm):
    """The branches in service that pypowsybl alone leaves closed at both ends."""
    before, _ = _connections(nm.network)
    in_service = before.index[before["connected1"] & before["connected2"]]
    nm.create_variant("probe", from_variant="switching")
    nm.set_working_variant("probe")
    lines, trafos = nm._lines_and_trafos(list(in_service))
    nm.network.update_lines(id=lines, connected1=[False] * len(lines), connected2=[False] * len(lines))
    nm.network.update_2_windings_transformers(
        id=trafos, connected1=[False] * len(trafos), connected2=[False] * len(trafos))
    after, _ = _connections(nm.network)
    nm.set_working_variant("switching")
    nm.remove_variant("probe")
    return [b for b in in_service if after.loc[b].all()]


def test_every_branch_opens_alone_then_closes_again(nm):
    stuck = _without_breaker(nm)
    assert len(stuck) >= 11  # 4 lines and 7 transformers, 2 more lines since pypowsybl 1.16
    branches, injections = _connections(nm.network)
    switches = nm.network.get_switches()["open"]

    for branch in stuck:
        nm.disconnect_line(branch)
        opened, injections_opened = _connections(nm.network)
        assert not opened.loc[branch].any()
        assert opened.drop(branch).equals(branches.drop(branch))
        assert injections_opened.equals(injections)

        nm.reconnect_line(branch)
        assert nm.network.get_switches()["open"].equals(switches)


def test_a_branch_with_breakers_opens_as_pypowsybl_opens_it(nm):
    stuck = set(_without_breaker(nm))
    branches, _ = _connections(nm.network)
    lines, trafos = nm._lines_and_trafos(
        [b for b in branches.index if branches.loc[b].all() and b not in stuck])
    nm.create_variant("alone", from_variant="switching")

    nm.disconnect_lines_batch(lines + trafos)
    opened = nm.network.get_switches()["open"]

    nm.set_working_variant("alone")
    nm.network.update_lines(id=lines, connected1=[False] * len(lines), connected2=[False] * len(lines))
    nm.network.update_2_windings_transformers(
        id=trafos, connected1=[False] * len(trafos), connected2=[False] * len(trafos))
    expected = nm.network.get_switches()["open"]
    nm.set_working_variant("switching")
    nm.remove_variant("alone")
    assert opened.equals(expected)


@pytest.mark.parametrize("order", [
    lambda b, on: {"set_line_status": [(b, 1 if on else -1)]},
    lambda b, on: {"set_bus": {"lines_or_id": {b: 1 if on else -1}, "lines_ex_id": {b: 1 if on else -1}}},
], ids=["set_line_status", "set_bus"])
def test_the_actions_open_and_close_it(nm, order):
    branch = _without_breaker(nm)[0]
    actions = ActionSpace(nm)

    actions(order(branch, False)).apply(nm)
    assert not _connections(nm.network)[0].loc[branch].any()

    actions(order(branch, True)).apply(nm)
    assert _connections(nm.network)[0].loc[branch].all()


def test_every_open_branch_can_be_closed(nm):
    branches, _ = _connections(nm.network)
    out = [b for b in branches.index if not branches.loc[b].all()]
    assert out

    for branch in out:
        nm.reconnect_line(branch)

    assert _connections(nm.network)[0].loc[out].all(axis=None)
