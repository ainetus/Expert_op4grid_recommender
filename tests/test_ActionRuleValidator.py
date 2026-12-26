# tests/test_expert_op4grid_analyzer.py

import pytest
import os
import sys
import numpy as np
import pandas as pd

# --- Test Setup: Add Project Root to Python path ---
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

# --- Mock Objects ---
# (Keep all Mock classes: MockAction, MockActionObject, MockActionSpace, MockObservation, MockEnv, MockAlphaDeesp, MockGraph, MockOverflowGraph, MockDistributionGraph)
# ... (Previous Mock class definitions are assumed here) ...
class MockAction:
    def __init__(self, **kwargs):
        defaults = {'line_or_set_bus': [0], 'line_ex_set_bus': [0], 'line_set_status': [0], 'load_set_bus': [0], 'line_or_change_bus': [0], 'line_ex_change_bus': [0], 'line_change_status': [0], 'load_change_bus': [0], '_set_topo_vect': [0], '_topo_vect_to_sub': [0]}
        for key, value in defaults.items(): setattr(self, key, np.array(kwargs.get(key, value)))
class MockActionObject:
    def __init__(self, substations_id=None, lines_ex_id=None, lines_or_id=None, set_line_status=None):
        self.substations_id = substations_id or []; self.lines_ex_id = lines_ex_id or {}; self.lines_or_id = lines_or_id or {}; self.set_line_status = set_line_status or []; self.content = {'set_line_status': self.set_line_status, 'set_bus': {'substations_id': self.substations_id}}
    def __add__(self, other): return self
    def get_topological_impact(self):
        subs_impacted = np.zeros(10, dtype=bool)
        if self.substations_id:
            sub_id = self.substations_id[0][0]
            if sub_id < len(subs_impacted): subs_impacted[sub_id] = True
        return [], subs_impacted
    def impact_on_objects(self): # Added method
        assigned_bus_list = []
        if self.substations_id:
            sub_id = self.substations_id[0][0]
            assigned_bus_list.append({'substation': sub_id})
        return {"topology": {"assigned_bus": assigned_bus_list}}
    def as_dict(self): return self.content
class MockActionSpace:
    def __call__(self, action_dict):
        set_bus = action_dict.get("set_bus", {}) # Return MockActionObject for discoverer tests
        return MockActionObject(substations_id=set_bus.get("substations_id"), lines_ex_id=set_bus.get("lines_ex_id"), lines_or_id=set_bus.get("lines_or_id"), set_line_status=action_dict.get("set_line_status"))
class MockObservation:
    def __init__(self, **kwargs):
        self.name_sub = np.array(kwargs.get('name_sub', [])); self.sub_topologies = kwargs.get('sub_topologies', {}); self.topo_vect = np.array(kwargs.get('topo_vect', [])); sub_info_arg = kwargs.get('sub_info'); self.sub_info = np.array(sub_info_arg) if sub_info_arg is not None else np.ones(len(self.name_sub), dtype=int); self.name_line = np.array(kwargs.get('name_line', [])); num_lines = len(self.name_line); self.rho = kwargs.get('rho', np.zeros(num_lines)); self.line_or_to_subid = np.array(kwargs.get('line_or_to_subid', np.zeros(num_lines, dtype=int))); self.line_ex_to_subid = np.array(kwargs.get('line_ex_to_subid', np.zeros(num_lines, dtype=int))); self.line_or_bus = np.array(kwargs.get('line_or_bus', np.ones(num_lines, dtype=int))); self.line_ex_bus = np.array(kwargs.get('line_ex_bus', np.ones(num_lines, dtype=int))); self.theta_or = np.array(kwargs.get('theta_or', np.zeros(num_lines))); self.theta_ex = np.array(kwargs.get('theta_ex', np.zeros(num_lines))); self.line_status = np.ones(num_lines, dtype=bool)
        class MockLoadP:
            def __init__(self, values): self._values = np.array(values if values is not None else [100.0])
            def sum(self): return self._values.sum()
        self.load_p = MockLoadP(kwargs.get('load_values')); self._simulate_return = kwargs.get('simulate_return')
    def sub_topology(self, sub_id): return self.sub_topologies.get(sub_id, [])
    def simulate(self, action, time_step): return self._simulate_return or (self, 0.0, False, {"exception": []})
    def __add__(self, action):
        new_attrs = self.__dict__.copy(); new_topo = self.topo_vect.copy()
        if hasattr(action, 'substations_id') and action.substations_id:
            for sub_id, topo in action.substations_id:
                if sub_id < len(self.sub_info):
                    start = int(np.sum(self.sub_info[:sub_id])); length = int(self.sub_info[sub_id])
                    if start + length <= len(new_topo): new_topo[start:start+length] = topo
        new_attrs['topo_vect'] = new_topo
        if '_simulate_return' in new_attrs: del new_attrs['_simulate_return']
        if 'load_p' in new_attrs: del new_attrs['load_p']
        return MockObservation(**new_attrs, load_values=self.load_p._values)
    def get_energy_graph(self): return None
    def get_obj_connect_to(self, substation_id):
         if substation_id < 2: return {'lines_or_id': [substation_id], 'lines_ex_id': [max(0, substation_id-1)]}
         else: return {'lines_or_id': [], 'lines_ex_id': []}
class MockEnv:
    def __init__(self, name_line=None, maintenance_array=None, name_sub=None):
        self.name_line = name_line if name_line is not None else ["L1", "L2", "L3"]; self.name_sub = name_sub if name_sub is not None else ["S1", "S2"]; maint_arr = maintenance_array if maintenance_array is not None else np.zeros((2, len(self.name_line)), dtype=bool)
        self.chronics_handler = type('Chronics', (), {'real_data': type('RealData', (), {'data': type('Data', (), {'maintenance_handler': type('Maintenance', (), {'array': maint_arr})()})()})()})(); self.action_space = MockActionSpace()
    def get_obs(self): return MockObservation(name_line=self.name_line, name_sub=self.name_sub)
class MockAlphaDeesp:
    def rank_current_topo_at_node_x(self, g, sub_id, **kwargs): return 1.0 if sub_id == 0 else 0.5
class MockGraph:
    def __init__(self, edge_data=None): self.edge_data = edge_data or {}; self._edges = list(self.edge_data.keys())
    def get_edge_data(self, u, v): return self.edge_data.get((u, v))
    def has_edge(self, u, v): return (u,v) in self._edges or (v,u) in self._edges
class MockOverflowGraph:
    def __init__(self, edge_data=None): self.g = MockGraph(edge_data=edge_data)
class MockDistributionGraph:
    def __init__(self): self.red_loops = pd.DataFrame(columns=["Path"])
    def get_dispatch_edges_nodes(self, only_loop_paths=False): return [], []
    def get_constrained_edges_nodes(self): return [], [], [], []


# Import the new validator class
from expert_op4grid_recommender.action_evaluation.rules import ActionRuleValidator
from expert_op4grid_recommender.action_evaluation.classifier import ActionClassifier

## Section 3: ActionRuleValidator Method Unit Tests ##
# These tests now instantiate ActionRuleValidator

# Fixture to create a validator instance with basic mocks
@pytest.fixture
def basic_validator():
    mock_obs = MockObservation(name_sub=["S0", "S1", "S2"], name_line=["L1", "L2", "L3"])
    mock_paths = ( (["L1"], ["S0"]), (["L2"], ["S1"]) ) # (constrained), (dispatch)
    return ActionRuleValidator(
        obs=mock_obs,
        action_space=MockActionSpace(),
        classifier=ActionClassifier(MockActionSpace()),
        hubs=["S0"],
        paths=mock_paths,
        by_description=True
    )

def test_validator_localize_line_action(basic_validator):
    assert basic_validator.localize_line_action(["L1"]) == "constrained_path"
    assert basic_validator.localize_line_action(["L2"]) == "dispatch_path"
    assert basic_validator.localize_line_action(["L3"]) == "out_of_graph"

def test_validator_localize_coupling_action(basic_validator):
    assert basic_validator.localize_coupling_action(["S0"]) == "hubs"
    # Need to adjust paths fixture if we want to test constrained path node localization
    # basic_validator.nodes_constrained_path = ["S1"] # Example adjustment
    # assert basic_validator.localize_coupling_action(["S1"]) == "constrained_path"
    assert basic_validator.localize_coupling_action(["S1"]) == "dispatch_path" # Based on fixture paths
    assert basic_validator.localize_coupling_action(["S2"]) == "out_of_graph"

def test_validator_check_rules(basic_validator):
    assert basic_validator.check_rules("open_line", "dispatch_path", [])[1] == "No line disconnection on dispatch path"
    assert basic_validator.check_rules("close_line", "constrained_path", [])[1] == "No line reconnection on constrained path"
    assert basic_validator.check_rules("open_coupling", "dispatch_path", [[1, 1]])[1] == "No node splitting on dispatch path" # Check single node case
    assert basic_validator.check_rules("open_coupling", "dispatch_path", [[1, 2]])[0] is False # Multi-node case is allowed

def test_c7_grid2op_coupling_is_localized_not_bypassed(basic_validator):
    """C7 regression: a grid2op-format coupling carries its substation only in
    ``content['set_bus']['substations_id']`` (no top-level ``VoltageLevelId``).
    The old code localized it to "unknown" so NO expert rule could fire — a
    silent, backend-specific bypass. It must now localize to its substation and
    be filtered by the same rule the pypowsybl-format action triggers."""
    # Current single-node topology at S1 (dispatch node) so
    # is_topo_subs_one_node holds; the action targets a *split* ([1, 2]) so it
    # is not caught by the "already in target state" short-circuit first.
    basic_validator.obs.sub_topologies = {1: [1, 1]}
    action_desc = {
        "description_unitaire": "Ouverture COUPL sur S1",
        "content": {"set_bus": {"substations_id": [(1, [1, 2])]}},
    }
    names, topo = basic_validator._resolve_coupling_subs(action_desc)
    assert names == ["S1"]           # resolved from substations_id, not "unknown"
    assert topo == [[1, 1]]          # PRE-action (current) topology
    do_filter, rule = basic_validator.verify_action(action_desc, topo)
    assert do_filter is True
    assert rule == "No node splitting on dispatch path"


def test_c7_pypowsybl_coupling_path_unchanged(basic_validator):
    """The VoltageLevelId (pypowsybl / REPAS) path is byte-identical."""
    basic_validator.obs.sub_topologies = {1: [1, 1]}
    action_desc = {
        "description_unitaire": "Ouverture COUPL sur S1",
        "VoltageLevelId": "S1",
    }
    names, topo = basic_validator._resolve_coupling_subs(action_desc)
    assert names == ["S1"]
    assert topo == [[1, 1]]
    do_filter, rule = basic_validator.verify_action(action_desc, topo)
    assert do_filter is True
    assert rule == "No node splitting on dispatch path"


def test_validator_verify_action_basic_checks(basic_validator):
    # Test disconnect already disconnected
    line_status_map={'L1': False, 'L2': True, 'L3': True}
    basic_validator.obs.line_status = np.array([val for val in line_status_map.values()])
    basic_validator._line_status_map=line_status_map# L1 is disconnected

    # FIX: Use French keyword "Ouverture"
    action_desc_open_l1 = {"description_unitaire": "Ouverture L1",
                           "content": {"set_bus": {"lines_ex_id": {"L1": -1}}}}
    filter_open, rule_open = basic_validator.verify_action(action_desc_open_l1, [])
    assert filter_open is True and rule_open == "No disconnection of a line already disconnected"

    # Test reconnect already connected
    line_status_map = {'L1': True, 'L2': True, 'L3': True}
    basic_validator.obs.line_status = np.array([val for val in line_status_map.values()])
    basic_validator._line_status_map = line_status_map  # L1 is disconnected
    # FIX: Use French keyword "Fermeture"
    action_desc_close_l1 = {"description_unitaire": "Fermeture L1",
                            "content": {"set_bus": {"lines_or_id": {"L1": 1}, "lines_ex_id": {"L1": 1}}}}
    filter_close, rule_close = basic_validator.verify_action(action_desc_close_l1, [])
    assert filter_close is True and rule_close == "No reconnection of a line already connected"

def test_validator_verify_action_rules_check(): # Removed fixture injection for isolation
    """Tests that the rule 'No line disconnection on dispatch path' is correctly applied."""
    # Setup mocks specifically for this test
    mock_obs = MockObservation(
        name_sub=["S0", "S1", "S2"],
        name_line=["L1", "L2", "L3"],
        line_status=np.array([True, True, True]) # All lines connected
    )
    mock_paths = (
        (["L1"], ["S0"]),  # Constrained: Line L1, Node S0
        (["L2"], ["S1"])   # Dispatch: Line L2, Node S1
    )
    validator = ActionRuleValidator(
        obs=mock_obs,
        action_space=MockActionSpace(),
        classifier=ActionClassifier(MockActionSpace()),
        hubs=["S0"],
        paths=mock_paths,
        by_description=True
    )

    # Action description using the correct keyword
    action_desc_open_l2 = {
        "description_unitaire": "Ouverture L2", # Correct keyword
        "content": {"set_bus": {"lines_ex_id": {"L2": -1}}}
    }

    # Call the method on the locally created instance
    filter_rule, rule_name = validator.verify_action(action_desc_open_l2, [])

    # Assert the expected outcome
    assert filter_rule is True, f"Expected filter_rule to be True, but got {filter_rule}"
    assert rule_name == "No line disconnection on dispatch path", f"Expected rule 'No line disconnection on dispatch path', but got {rule_name}"


## Section 4: "Action already in target state" filter rule tests ##

def test_validator_filter_set_bus_already_in_target_state():
    """Test that an action whose set_bus matches current bus assignments is filtered."""
    # All lines on bus 1, action also targets bus 1 → no-op
    mock_obs = MockObservation(
        name_sub=["S0", "S1", "S2"],
        name_line=["L1", "L2", "L3"],
        line_or_bus=np.array([1, 1, 1]),
        line_ex_bus=np.array([1, 1, 1]),
    )
    mock_paths = ((["L1"], ["S0"]), (["L2"], ["S1"]))
    validator = ActionRuleValidator(
        obs=mock_obs,
        action_space=MockActionSpace(),
        classifier=ActionClassifier(MockActionSpace()),
        hubs=["S0"],
        paths=mock_paths,
        by_description=True,
    )

    # Coupling action that targets bus 1 for L1 origin and extremity — already on bus 1
    action_desc = {
        "description_unitaire": "Ouverture COUPL S0",
        "VoltageLevelId": "S0",
        "content": {"set_bus": {"lines_or_id": {"L1": 1}, "lines_ex_id": {"L1": 1}}},
    }
    do_filter, rule = validator.verify_action(action_desc, [])
    assert do_filter is True
    assert rule == "Action already in target state"


def test_validator_no_filter_set_bus_different_from_current():
    """Test that an action whose set_bus differs from current state is NOT filtered by this rule."""
    # L1 currently on bus 1, action targets bus 2 → real change
    mock_obs = MockObservation(
        name_sub=["S0", "S1", "S2"],
        name_line=["L1", "L2", "L3"],
        line_or_bus=np.array([1, 1, 1]),
        line_ex_bus=np.array([1, 1, 1]),
    )
    mock_paths = ((["L1"], ["S0"]), (["L2"], ["S1"]))
    validator = ActionRuleValidator(
        obs=mock_obs,
        action_space=MockActionSpace(),
        classifier=ActionClassifier(MockActionSpace()),
        hubs=["S0"],
        paths=mock_paths,
        by_description=True,
    )

    # Action targets bus 2 for L1 origin — differs from current bus 1
    action_desc = {
        "description_unitaire": "Ouverture COUPL S0",
        "VoltageLevelId": "S0",
        "content": {"set_bus": {"lines_or_id": {"L1": 2}, "lines_ex_id": {"L1": 1}}},
    }
    do_filter, rule = validator.verify_action(action_desc, [])
    # Should NOT be filtered by the target-state rule (may be filtered by other rules)
    assert rule != "Action already in target state"


def test_validator_filter_switches_already_in_target_state():
    """Test that a switch-based action is filtered when switches are already in target state."""
    mock_obs = MockObservation(
        name_sub=["S0", "S1", "S2"],
        name_line=["L1", "L2", "L3"],
    )
    mock_paths = ((["L1"], ["S0"]), (["L2"], ["S1"]))
    validator = ActionRuleValidator(
        obs=mock_obs,
        action_space=MockActionSpace(),
        classifier=ActionClassifier(MockActionSpace()),
        hubs=["S0"],
        paths=mock_paths,
        by_description=True,
    )
    # Simulate pypowsybl switch states: switch is already open
    validator._current_switch_states = {
        "S0_COUPL_OC": True,  # already open
    }

    action_desc = {
        "description_unitaire": "Ouverture COUPL S0",
        "VoltageLevelId": "S0",
        "content": {"set_bus": {}},
        "switches": {"S0_COUPL_OC": True},  # target: open (same as current)
    }
    do_filter, rule = validator.verify_action(action_desc, [])
    assert do_filter is True
    assert rule == "Action already in target state"


def test_validator_no_filter_switches_different_from_current():
    """Test that a switch-based action is NOT filtered when switch state differs."""
    mock_obs = MockObservation(
        name_sub=["S0", "S1", "S2"],
        name_line=["L1", "L2", "L3"],
    )
    mock_paths = ((["L1"], ["S0"]), (["L2"], ["S1"]))
    validator = ActionRuleValidator(
        obs=mock_obs,
        action_space=MockActionSpace(),
        classifier=ActionClassifier(MockActionSpace()),
        hubs=["S0"],
        paths=mock_paths,
        by_description=True,
    )
    # Switch is currently closed, action targets open → real change
    validator._current_switch_states = {
        "S0_COUPL_OC": False,  # currently closed
    }

    action_desc = {
        "description_unitaire": "Ouverture COUPL S0",
        "VoltageLevelId": "S0",
        "content": {"set_bus": {}},
        "switches": {"S0_COUPL_OC": True},  # target: open (differs from current)
    }
    do_filter, rule = validator.verify_action(action_desc, [])
    # Should NOT be filtered by the target-state rule
    assert rule != "Action already in target state"


def test_validator_filter_switches_with_prefix_stripping():
    """Test that switch ID prefix stripping works for matching."""
    mock_obs = MockObservation(
        name_sub=["S0", "S1", "S2"],
        name_line=["L1", "L2", "L3"],
    )
    mock_paths = ((["L1"], ["S0"]), (["L2"], ["S1"]))
    validator = ActionRuleValidator(
        obs=mock_obs,
        action_space=MockActionSpace(),
        classifier=ActionClassifier(MockActionSpace()),
        hubs=["S0"],
        paths=mock_paths,
        by_description=True,
    )
    # Network has switch without prefix; action references it with prefix
    validator._current_switch_states = {
        "COUPL_OC": True,  # already open (no prefix)
    }

    action_desc = {
        "description_unitaire": "Ouverture COUPL S0",
        "VoltageLevelId": "S0",
        "content": {"set_bus": {}},
        "switches": {"S0_COUPL_OC": True},  # prefix "S0_" stripped → matches "COUPL_OC"
    }
    do_filter, rule = validator.verify_action(action_desc, [])
    assert do_filter is True
    assert rule == "Action already in target state"


def test_validator_looks_at_the_nodes_for_a_splitting_only():
    """The other rules do not depend on them."""
    def unread():
        raise AssertionError("not needed")
        yield

    validator = _validator_of(MockObservation(name_sub=["S0", "S1"], name_line=["L1", "L2"]))
    assert validator.check_rules("open_line", "constrained_path", unread())[0] is False
    assert validator.check_rules("close_coupling", "constrained_path", unread())[1] == "No node merging on constrained path"
    with pytest.raises(AssertionError):
        validator.check_rules("open_coupling", "dispatch_path", unread())


def test_validator_reads_each_substation_once():
    """An observation builds its topology again at each read, and hundreds of
    candidates act on the same few substations."""
    obs = MockObservation(name_sub=["S0", "S1"], name_line=["L1", "L2"],
                          sub_topologies={0: np.array([1, 1, 1]), 1: np.array([1, 2])})
    reads, sub_topology = [], obs.sub_topology
    obs.sub_topology = lambda sub_id: reads.append(sub_id) or sub_topology(sub_id)
    validator = _validator_of(obs)
    for target, same in (([1, 1, 1], True), ([1, 2, 1], False), ([1, 1, 1], True)):
        action = {"description_unitaire": "Fermeture COUPL S0", "VoltageLevelId": "S0",
                  "content": {"set_bus": {"substations_id": [(0, target)]}}}
        assert validator.verify_action(action, [np.array([1, 1, 1])])[0] is same
    assert reads == [0]


def _validator_of(obs):
    return ActionRuleValidator(
        obs=obs, action_space=MockActionSpace(), classifier=ActionClassifier(MockActionSpace()),
        hubs=["S0"], paths=((["L1"], ["S0"]), (["L2"], ["S1"])), by_description=True)


def test_validator_filter_substations_id_already_in_target():
    """Test that a substations_id topology action matching current topo is filtered."""
    mock_obs = MockObservation(
        name_sub=["S0", "S1"],
        name_line=["L1", "L2"],
        sub_topologies={0: np.array([1, 1, 1]), 1: np.array([1, 1])},
    )
    mock_paths = ((["L1"], ["S0"]), (["L2"], ["S1"]))
    validator = ActionRuleValidator(
        obs=mock_obs,
        action_space=MockActionSpace(),
        classifier=ActionClassifier(MockActionSpace()),
        hubs=["S0"],
        paths=mock_paths,
        by_description=True,
    )

    # Action targets the same topology already present at S0
    action_desc = {
        "description_unitaire": "Fermeture COUPL S0",
        "VoltageLevelId": "S0",
        "content": {"set_bus": {"substations_id": [(0, [1, 1, 1])]}},
    }
    do_filter, rule = validator.verify_action(action_desc, [np.array([1, 1, 1])])
    assert do_filter is True
    assert rule == "Action already in target state"

