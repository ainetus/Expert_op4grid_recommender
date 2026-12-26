# expert_op4grid_recommender/pypowsybl_backend/grouped_simulation.py
"""
Several actions simulated in one run.

``start.simulate(action)`` copies the N-1 state, hands the whole network over to
the load flow, solves it and reads every table back, once per action. Here a
security analysis of pypowsybl solves them all: the network is handed over once,
the N-1 state is solved once, and each action starts from it.

The equations and the settings are those of ``simulate``, but for the precision
at which the calculation stops (``PRECISION``). ``simulate`` stops once production
and consumption balance within 1 MW, which leaves a loading up to a tenth of a
point off: two ways to the same state differ by as much. The run goes on further,
in the same time. Its loadings are those of an exact load flow, to a few
thousandths of a point, and differ from ``simulate``'s by the latter's tolerance.

What the run could solve otherwise than ``simulate`` is left to ``simulate``:
see :func:`simulate_together`.
"""

import logging
from typing import Any, Callable, Dict, Generator, List, Mapping, NamedTuple, Sequence, Set, Tuple

import numpy as np
import pandas as pd
import pypowsybl.loadflow as lf
import pypowsybl.security as security

from .action_space import (
    BusAction,
    LineStatusAction,
    PhaseShifterAction,
    PowerReductionAction,
    SwitchAction,
    resolve_switch_id,
)
from .observation import PypowsyblAction, PypowsyblObservation, SolvedElsewhere, StateTables, read_state_tables

logger = logging.getLogger(__name__)

#: When the run stops: production and consumption balanced within 0.01 MW (1 MW
#: by default), and the equations of the network solved a hundred times closer
#: than by default. The second one matters after the opening of a coupler: the
#: default leaves the power of a line 0.15 MW off, 0.4 point on a small one.
PRECISION = {"slackBusPMaxMismatch": "0.01", "newtonRaphsonConvEpsPerEq": "1e-6"}

#: How far the N-1 state of the run may be from the one the actions start from,
#: as a share of the limits. Both tolerances together stay far below.
SAME_LOADING = 0.005

#: By how much the production the state gives to a voltage level may differ from
#: what the flows of the run carry away from it: the tolerance of ``simulate``.
SAME_POWER_MW = 1.0

#: A generator with a smaller target is a stopped one for the load flow.
STOPPED_MW = 1e-4

#: Fewer actions than this take no longer one by one: the run has to solve the
#: N-1 state again first.
WORTH_A_RUN = 4

#: A security analysis simulates actions after a contingency only. This one
#: changes nothing: see ``_Run._switch_to_nowhere``.
_NOTHING = "nothing"


class NotTogether(Exception):
    """Why an action, or all of them, is left to ``simulate``."""


def simulate_together(
    start: PypowsyblObservation, actions: Mapping[str, PypowsyblAction], fast_mode: bool = True,
) -> Dict[str, SolvedElsewhere]:
    """The state after each action, from ``start``: what ``start.simulate`` gives.

    Args:
        start: The observation of the N-1 state, on its own network variant
        actions: The actions to simulate, by id
        fast_mode: The load-flow mode, as in ``simulate``

    Returns:
        The states, by action id. An action is missing when ``start.simulate`` has
        to simulate it: its load flow did not converge, it cuts off a part of the
        grid or brings one back, it puts both ends of a transformer on one node,
        it starts or stops a generator that holds the voltage, other generators
        than in ``simulate`` make up for it. They all are when nothing guarantees
        the same results: a load flow in DC, tap changers or shunts that regulate,
        a run that does not find ``start`` again.
    """
    return dict(_states_together(start, actions, fast_mode))


def _states_together(
    start: PypowsyblObservation, actions: Mapping[str, PypowsyblAction], fast_mode: bool,
) -> Generator[Tuple[str, SolvedElsewhere], None, None]:
    """:func:`simulate_together`, one state at a time, in the order of ``actions``.
    The network is no longer needed once the first one is there."""
    try:
        run = _Run(start, fast_mode)
        run.solve(actions)
    except NotTogether as reason:
        logger.info("[grouped] actions simulated one by one: %s", reason)
        return
    except Exception:
        logger.warning("[grouped] actions simulated one by one", exc_info=True)
        return
    finally:
        # As simulate() leaves it
        start._network_manager.set_working_variant(start._network_manager.base_variant_id)
    for action_id in run.changes:
        try:
            state = run.state_after(action_id)
        except NotTogether as reason:
            logger.info("[grouped] %s simulated on its own: %s", action_id, reason)
        except Exception:
            logger.warning("[grouped] %s simulated on its own", action_id, exc_info=True)
        else:
            yield action_id, state


def grouped_simulations(
    actions: Sequence[Tuple[str, Any]], simulate_here: Callable[[Any], Tuple[Any, dict]], start: Any, fast_mode: bool,
) -> Generator[Tuple[Any, dict], None, None]:
    """A ``context["simulate_actions"]`` (``utils/reassessment.py``) that simulates
    the actions together, and one by one those that cannot be, or a few."""
    states = _states_together(start, dict(actions), fast_mode) if len(actions) >= WORTH_A_RUN else iter(())
    together, state = 0, next(states, None)
    for action_id, action in actions:
        if state is not None and state[0] == action_id:
            together += 1
            yield state[1], {"exception": []}
            state = next(states, None)
        else:
            yield simulate_here(action)
    logger.info("[grouped] %d of %d action(s) simulated in one run", together, len(actions))


class _Setting(NamedTuple):
    """A setting an action can change, for the equipment of one kind."""

    name: str
    read: Callable[..., pd.DataFrame]
    write: Callable[..., None]

    def of(self, ids: Sequence[str]) -> pd.Series:
        return self.read(id=list(ids), attributes=[self.name])[self.name]


class _Change(NamedTuple):
    """What an action changes on the network, and the tables after it."""

    settings: Dict[str, pd.Series]  # {kind of equipment: new setting by id}
    tables: StateTables  # without the flows, nor the voltages
    sections: pd.Series  # the bus of each busbar section


class _Run:
    """The simulations of a group of actions from one N-1 state."""

    def __init__(self, start: PypowsyblObservation, fast_mode: bool):
        self.start = start
        self.fast_mode = fast_mode
        self.nm = start._network_manager
        self.net = net = self.nm.network
        self.settings = {
            "switches": _Setting("open", net.get_switches, net.update_switches),
            "loads": _Setting("p0", net.get_loads, net.update_loads),
            "gens": _Setting("target_p", net.get_generators, net.update_generators),
            "taps": _Setting("tap", net.get_phase_tap_changers, net.update_phase_tap_changers),
        }

    def solve(self, actions: Mapping[str, PypowsyblAction]) -> None:
        """Do the run, for all of the ``actions`` that can be in it."""
        nm, variant = self.nm, self.start._variant_id
        if nm._default_dc:
            raise NotTogether("load flow in DC")
        if variant is None:
            raise NotTogether("the state they start from has no network variant")
        if nm.regulates_in_steps:
            raise NotTogether("tap changers or shunts regulate")

        self.actions = actions
        self.changes: Dict[str, _Change] = {}
        copy = f"{variant}_grouped"
        nm.create_variant(copy, from_variant=variant)
        try:
            nm.set_working_variant(copy)
            self._read_start()
            for action_id, action in actions.items():
                try:
                    self.changes[action_id] = self._change(action)
                except NotTogether as reason:
                    logger.info("[grouped] %s simulated on its own: %s", action_id, reason)
        finally:
            nm.set_working_variant(variant)
            nm.remove_variant(copy)

        self.operations = {action_id: self._operations(change) for action_id, change in self.changes.items()}
        self._solve({action_id: wanted for action_id, wanted in self.operations.items() if wanted})

    def state_after(self, action_id: str) -> SolvedElsewhere:
        """The state after one of the ``changes``."""
        change, acts = self.changes[action_id], bool(self.operations[action_id])
        # An action without an effect leaves the N-1 state as it is
        state = SolvedElsewhere(self.start, self.actions[action_id], fast_mode=self.fast_mode,
                                tables=self._solved(action_id, change) if acts else change.tables)
        if acts:
            state._gen_q = np.full(len(state._gen_q), np.nan)  # the run does not give it
        return state

    def _read_start(self) -> None:
        nm, net = self.nm, self.net
        self.before = self.start._read or read_state_tables(nm)
        sections = net.get_busbar_sections(attributes=["bus_id", "voltage_level_id"])
        self.sections, self.section_levels = sections["bus_id"], sections["voltage_level_id"]
        self.outputs = _Outputs(net, self.before)
        levels = pd.Index(nm.name_sub)
        self.places = [levels.get_indexer(ends) for ends in (
            *nm.line_voltage_levels,
            nm._cached_load_df["voltage_level_id"].reindex(self.before.loads.index),
            nm._cached_gen_df["voltage_level_id"].reindex(self.before.gens.index))]

    # --- What an action changes ---------------------------------------------------

    def _change(self, action: PypowsyblAction) -> _Change:
        """Apply ``action`` on the copy of the N-1 state, look at what it changed, undo it."""
        before = {kind: self.settings[kind].of(ids) for kind, ids in self._touched(action).items() if len(ids)}
        settings = {}
        try:
            action.apply(self.nm)
            for kind, setting in before.items():
                after = self.settings[kind].of(setting.index)
                if (after != setting).any():
                    settings[kind] = after[after != setting]
            if "gens" in settings and self.outputs.starts_or_stops(settings["gens"]):
                raise NotTogether("it starts or stops a generator that holds the voltage")
            return _Change(settings, *self._tables_after(settings))
        finally:
            for kind, setting in before.items():
                self.settings[kind].write(setting.to_frame())

    def _touched(self, action: PypowsyblAction) -> Dict[str, Sequence[str]]:
        """The equipment whose settings ``action`` may change."""
        levels: Set[str] = set()
        loads: List[str] = []
        gens: List[str] = []
        taps: List[str] = []
        for modification in action._modifications:
            part = getattr(modification, "__self__", None)
            if isinstance(part, PowerReductionAction):
                loads += part.loads_p
                gens += part.gens_p
            elif isinstance(part, PhaseShifterAction):
                taps += part.pst_tap
            elif isinstance(part, LineStatusAction):
                levels |= self._ends(line for line, _ in part.line_changes)
            elif isinstance(part, SwitchAction):
                ids = [resolve_switch_id(switch, self.nm.switch_ids) for switch in part.switch_states]
                levels |= set(self.nm.switch_levels[[switch for switch in ids if switch]])
            elif isinstance(part, BusAction) and not (part.loads_bus or part.gens_bus):
                levels |= self._ends([*part.lines_or_bus, *part.lines_ex_bus])
                levels |= {self.nm.name_sub[sub] for sub in part.substations if 0 <= sub < len(self.nm.name_sub)}
            else:
                raise NotTogether(f"unknown change {type(part).__name__}")
        if not levels <= self.nm.node_breaker_levels:
            raise NotTogether("a voltage level without switches")
        known = self.nm.switch_levels
        switches = known.index[known.isin(levels)] if levels else []
        return {"switches": switches, "loads": loads, "gens": gens, "taps": taps}

    def _ends(self, branches) -> Set[str]:
        """The voltage levels at the ends of ``branches``."""
        rows = [self.nm._line_name_to_idx[branch] for branch in branches if branch in self.nm._line_name_to_idx]
        return {level for ends in self.nm.line_voltage_levels for level in ends[rows]}

    def _tables_after(self, settings: Dict[str, pd.Series]) -> Tuple[StateTables, pd.Series]:
        """The tables of the copy, once ``settings`` are changed, and the bus of
        each busbar section: who is where. The rest of them comes from the run."""
        branches, buses, loads, gens = self.before
        if "loads" in settings:
            loads = loads.copy()
            loads.loc[settings["loads"].index, "p"] = settings["loads"]
        if "gens" in settings:
            gens = gens.copy()
            gens.loc[settings["gens"].index, "target_p"] = settings["gens"]
        if "switches" not in settings:
            return StateTables(branches, buses, loads, gens), self.sections

        net, nm = self.net, self.nm
        levels = set(nm.switch_levels[settings["switches"].index])
        at = np.logical_or(*(pd.Series(ends).isin(levels).values for ends in nm.line_voltage_levels))
        lines, trafos = nm._lines_and_trafos(list(nm.name_line[at]))
        ends = ["connected1", "connected2", "bus1_id", "bus2_id"]
        branches = branches.copy()
        for ids, read in ((lines, net.get_lines), (trafos, net.get_2_windings_transformers)):
            if ids:
                branches.loc[ids, ends] = read(id=ids, attributes=ends)[ends]
        injections = []
        for table, known, read in ((loads, nm._cached_load_df, net.get_loads),
                                   (gens, nm._cached_gen_df, net.get_generators)):
            ids = list(known.index[known["voltage_level_id"].isin(levels)])
            if ids:
                table = table.copy()
                now = read(id=ids, attributes=["bus_id", "connected"])
                if (now["connected"] != table.loc[ids, "connected"]).any():
                    raise NotTogether("it connects or disconnects a load or a generator")
                table.loc[ids, "bus_id"] = now["bus_id"]
            injections.append(table)
        in_service = branches.loc[trafos, "connected1"] & branches.loc[trafos, "connected2"]
        if (in_service & (branches.loc[trafos, "bus1_id"] == branches.loc[trafos, "bus2_id"])).any():
            raise NotTogether("it puts both ends of a transformer on one node")  # see loop_flows.py
        for level in levels:
            buses = self._buses_now(buses, level)
        there = list(self.section_levels.index[self.section_levels.isin(levels)])
        sections = self.sections.copy()
        if there:
            sections[there] = net.get_busbar_sections(id=there, attributes=["bus_id"])["bus_id"]
        return StateTables(branches, buses, *injections), sections

    def _buses_now(self, buses: pd.DataFrame, level: str) -> pd.DataFrame:
        """``buses``, with those of ``level`` as they are now. The table of the whole
        grid takes twenty times longer to read."""
        ids = pd.Index([bus for bus in self.net.get_bus_breaker_topology(level).buses["bus_id"].unique() if bus])
        at = np.flatnonzero((buses["voltage_level_id"] == level).values)
        # A new node is in the main part of the grid, or the run finds no voltage
        # there. The network takes much longer to tell.
        component = buses["connected_component"].iloc[at].reindex(ids).fillna(0).astype(int)
        now = pd.DataFrame({"voltage_level_id": level, "connected_component": component}, index=ids)
        first = at[0] if len(at) else len(buses)
        return pd.concat([rows for rows in (buses.iloc[:first], now, buses.iloc[first + len(at):]) if len(rows)])

    # --- The run ------------------------------------------------------------------

    def _operations(self, change: _Change) -> List[Tuple[Any, ...]]:
        """What to do in the run: the kind of each operation, then its arguments."""
        settings = {kind: change.settings.get(kind, pd.Series(dtype=object)).items() for kind in self.settings}
        steps = self.outputs.steps(change.tables.gens["target_p"], self._more_load(change.tables))
        return [
            *(("switch", switch, bool(is_open)) for switch, is_open in settings["switches"]),
            *(("load_active_power", load, False, float(p0)) for load, p0 in settings["loads"]),
            *(("generator_active_power", gen, True, float(step)) for gen, step in steps.items()),
            *(("phase_tap_changer_position", trafo, False, int(tap)) for trafo, tap in settings["taps"]),
        ]

    def _solve(self, operations: Dict[str, List[Tuple[Any, ...]]]) -> None:
        if not operations:
            return
        analysis = security.create_analysis()
        analysis.add_single_element_contingency(self._switch_to_nowhere(operations), _NOTHING)
        for action_id, wanted in operations.items():
            ids = [f"{action_id}/{i}" for i in range(len(wanted))]
            for operation_id, (kind, *args) in zip(ids, wanted):
                getattr(analysis, f"add_{kind}_action")(operation_id, *args)
            analysis.add_operator_strategy(action_id, _NOTHING, ids)
        analysis.add_monitored_elements(
            branch_ids=list(self.nm.name_line), voltage_level_ids=list(self.nm.name_sub))

        parameters = self.nm.ac_parameters(self.fast_mode)
        parameters.provider_parameters = {**parameters.provider_parameters, **PRECISION}
        # An action may bring back a busbar that has no previous voltage
        parameters.voltage_init_mode = lf.VoltageInitMode.DC_VALUES
        parameters = security.Parameters(load_flow_parameters=parameters)
        parameters.provider_parameters = {"threadCount": "1", "contingencyPropagation": "false"}
        self.result = analysis.run_ac(self.net, parameters)
        self.flows, self.voltages = self.result.branch_results, self.result.bus_results

        if self.result.pre_contingency_result.status.name != "CONVERGED":
            raise NotTogether("the N-1 state did not converge")
        flows = self._flows("", "")
        for side, limits in (("i1", self.start._limit_or), ("i2", self.start._limit_ex)):
            gap = np.nan_to_num(flows[side].values) - np.nan_to_num(self.before.branches[side].values)
            if (np.abs(gap) > SAME_LOADING * np.asarray(limits)).any():
                raise NotTogether("the run does not find the N-1 state they start from")
        self.dead_buses = self._dead(self._bus_voltages("", "", self.before.buses, self.sections))
        self.left_over = self._left_over(flows, self.before.loads, self._produced(flows, self.before))

    def _switch_to_nowhere(self, operations: Dict[str, List[Tuple[Any, ...]]]) -> str:
        """A closed switch that leads nowhere, such as the disconnector of a branch
        whose breaker is open: to open it changes nothing."""
        operated = {name for wanted in operations.values() for kind, name, *_ in wanted if kind == "switch"}
        out = ~self.start._line_status
        for level in dict.fromkeys(level for ends in self.nm.line_voltage_levels for level in ends[out]):
            if level not in self.nm.node_breaker_levels:
                continue
            topology = self.net.get_node_breaker_topology(level)
            switches, nodes = topology.switches, topology.nodes
            closed = switches[~switches["open"].astype(bool)]
            links = pd.concat([table[end] for table in (closed, topology.internal_connections)
                               for end in ("node1", "node2")]).value_counts()
            nowhere = set(links.index[links == 1]) & set(nodes.index[nodes["connectable_id"] == ""])
            nowhere -= set(switches.loc[switches.index.isin(operated), ["node1", "node2"]].values.ravel())
            for end in ("node1", "node2"):
                found = closed.index[closed[end].isin(nowhere)]
                if len(found):
                    return found[0]
        raise NotTogether("no switch to open without an effect")

    def _solved(self, action_id: str, change: _Change) -> StateTables:
        """The tables after an action, with what the run found."""
        strategy = self.result.operator_strategy_results.get(action_id)
        if strategy is None or strategy.status.name != "CONVERGED":
            raise NotTogether("its load flow did not converge")

        branches, buses, loads, gens = change.tables
        flows = self._flows(_NOTHING, action_id)
        without = flows["p1"].isna() & branches["connected1"] & branches["connected2"]
        if (without & self.before.branches["p1"].notna()).any():
            raise NotTogether("it leaves a branch in service without a flow")
        voltages = self._bus_voltages(_NOTHING, action_id, buses, change.sections)
        if self._dead(voltages) != self.dead_buses:
            raise NotTogether("it cuts off a part of the grid, or brings one back")
        outputs = self._produced(flows, change.tables)
        if np.abs(self._left_over(flows, loads, outputs) - self.left_over).max() > SAME_POWER_MW:
            raise NotTogether("other generators make up for it")

        return StateTables(
            branches=branches.assign(**{side: flows[side] for side in ("p1", "q1", "i1", "p2", "q2", "i2")}),
            buses=buses.assign(v_mag=voltages["v_mag"], v_angle=voltages["v_angle"]),
            loads=loads,
            gens=gens.assign(p=-outputs),
        )

    @staticmethod
    def _after(contingency: str, strategy: str, results: pd.DataFrame) -> pd.DataFrame:
        """The results after an action, by branch or by bus."""
        own = results.xs((contingency, strategy), level=["contingency_id", "operator_strategy_id"])
        return own.droplevel(list(range(own.index.nlevels - 1))) if own.index.nlevels > 1 else own

    def _flows(self, contingency: str, strategy: str) -> pd.DataFrame:
        return self._after(contingency, strategy, self.flows).reindex(self.nm.name_line)

    def _bus_voltages(self, contingency: str, strategy: str, buses: pd.DataFrame, sections: pd.Series) -> pd.DataFrame:
        """The voltage of each of the ``buses``. The run gives it by busbar section,
        and under the id of the bus when it has none."""
        voltages = self._after(contingency, strategy, self.voltages)
        voltages = voltages[voltages["v_mag"].notna().values]
        bus = sections.reindex(voltages.index)
        voltages.index = bus.where(bus.notna(), voltages.index).values
        return voltages[~voltages.index.duplicated()].reindex(buses.index)

    @staticmethod
    def _dead(voltages: pd.DataFrame) -> Set[str]:
        return set(voltages.index[voltages["v_mag"].isna()])

    def _more_load(self, tables: StateTables) -> float:
        return float(np.nansum(tables.loads["p"]) - np.nansum(self.before.loads["p"]))

    def _produced(self, flows: pd.DataFrame, tables: StateTables) -> np.ndarray:
        """What each generator produces: the N-1 state, the loads and the losses that changed."""
        before = self.before.branches
        more_losses = float(np.nansum(flows["p1"] + flows["p2"]) - np.nansum(before["p1"] + before["p2"]))
        return self.outputs.after(tables.gens["target_p"], self._more_load(tables) + more_losses)

    def _left_over(self, flows: pd.DataFrame, loads: pd.DataFrame, outputs: np.ndarray) -> np.ndarray:
        """By voltage level, what the flows and the loads take beyond the ``outputs``
        there: the other equipment, the same whatever the action."""
        powers = (flows["p1"].values, flows["p2"].values, loads["p"].values, -outputs)
        return sum(np.bincount(place, np.nan_to_num(power), len(self.nm.name_sub))
                   for place, power in zip(self.places, powers))


class _Outputs:
    """What each generator produces, by the rule of the load flow.

    The run gives the flows, not the outputs. The load flow shares out what the
    targets lack, or have in excess, between the generators, in proportion to
    their maximum power and within their limits.
    """

    def __init__(self, net: Any, tables: StateTables):
        gens = net.get_generators(attributes=["min_p", "max_p", "voltage_regulator_on"]).reindex(tables.gens.index)
        control = net.get_extensions("activePowerControl")
        self.min_p, self.max_p = gens["min_p"].values, gens["max_p"].values
        # Out of the voltage control too when it is stopped, unless it can run at 0 MW
        self.stops = gens["voltage_regulator_on"].astype(bool) & (gens["min_p"] > 0)
        self.weight = self.max_p.copy()
        self.excluded = ~tables.gens["connected"].values.astype(bool) | tables.gens["p"].isna().values
        if len(control):
            control = control.reindex(tables.gens.index)
            droop = control["droop"].where(control["droop"] > 0, 4.0).values  # 4 % unless told otherwise
            self.weight = self.weight * 4.0 / droop
            self.excluded |= (control["participate"] == False).values  # noqa: E712 - NaN when absent
        self.targets = tables.gens["target_p"]
        self.before = -np.nan_to_num(tables.gens["p"].values)
        self.share = self._share_for(self.targets.values, self.before.sum())
        self.by_rule = self._at(self.targets.values, self.share)
        if np.abs(self.by_rule - self.before).max(initial=0.0) > 1.0:
            raise NotTogether("the generators share the imbalance by another rule")

    def _at(self, targets: np.ndarray, share: float) -> np.ndarray:
        """The outputs when each generator moves by ``share`` of its maximum power."""
        low = np.where(targets > 0, np.maximum(self.min_p, 0.0), self.min_p)
        high = np.where(targets < 0, np.minimum(self.max_p, 0.0), self.max_p)
        moves = (~self.excluded & (np.abs(targets) > STOPPED_MW) & (self.max_p <= 10_000.0) & (self.max_p > self.min_p)
                 & (targets <= self.max_p) & ((targets >= self.min_p) | (self.min_p <= 0)))
        outputs = np.where(moves, np.clip(targets + share * self.weight, low, high), targets)
        return np.where(self.excluded & (self.before == 0), 0.0, outputs)

    def _share_for(self, targets: np.ndarray, total: float) -> float:
        low, high = -1.0, 1.0
        for _ in range(45):
            middle = (low + high) / 2
            low, high = (middle, high) if self._at(targets, middle).sum() < total else (low, middle)
        return (low + high) / 2

    def starts_or_stops(self, targets: pd.Series) -> bool:
        """Whether one of these generators starts or stops to hold the voltage with
        its new target. In the run, it goes on as in the N-1 state."""
        ids = targets.index[self.stops[targets.index]]
        return bool(((targets[ids].abs() > STOPPED_MW) != (self.targets[ids].abs() > STOPPED_MW)).any())

    def after(self, targets: pd.Series, more: float) -> np.ndarray:
        """The outputs with these ``targets``, and ``more`` MW in all than in the N-1 state."""
        return self._at(targets.values, self._share_for(targets.values, self.before.sum() + more))

    def steps(self, targets: pd.Series, more_load: float) -> pd.Series:
        """By how much to move each generator, for the run to end with the outputs of
        ``simulate``. The run counts from the outputs of the N-1 state, ``simulate``
        from the targets: they part when a generator is at one of its limits."""
        if not more_load and targets is self.targets:
            return pd.Series(dtype=float)
        after = self.after(targets, more_load)
        moved = self._at(targets.values, self.share) - self.by_rule
        start = self.by_rule + moved
        alone = self._at(start, self._share_for(start, after.sum()))
        if np.abs(alone - after).max(initial=0.0) > SAME_POWER_MW / 10:
            moved = after - self.by_rule
        return pd.Series(moved, index=targets.index)[moved != 0]
