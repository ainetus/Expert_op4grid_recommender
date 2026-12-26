# Simulation pipeline — pypowsybl backend

This document explains how `expert_op4grid_recommender` actually
**simulates** a contingency, an action, or a (contingency + action)
combination on a pypowsybl-backed network. It covers the mechanism, the
parameters, the hypotheses, and every mode the pipeline exposes.

The library has two interchangeable backends — **grid2op** (legacy) and
**pypowsybl** (current default). This document focuses on the pypowsybl
backend because it is the one used in production (Co-Study4Grid + every
recent CLI / pytest workflow). The grid2op path is preserved for parity
tests; its simulation semantics are externally defined and not repeated
here.

## 1. Object model (one-paragraph summary)

```
SimulationEnvironment           ← top-level container, grid2op-shaped
 ├── NetworkManager             ← wraps pypowsybl.network.Network
 │    ├── lf_parameters         ← pypowsybl.loadflow.Parameters
 │    ├── base_variant          ← clean snapshot of the network
 │    └── variants (named)      ← cheap copies for what-if branches
 ├── ActionSpace                ← turns dict payloads into PypowsyblAction
 ├── thermal_limits             ← {line_id → A_max} after threshold mult.
 └── current_obs                ← PypowsyblObservation lazily built
                                    from network state
```

`PypowsyblObservation.simulate(action)` is the main entry point. It is
shaped to be a drop-in for grid2op's `obs.simulate(action)`. Under the
hood:

1. clone the current variant → a fresh named variant ;
2. apply the action ;
3. run a load flow ;
4. wrap the resulting network state in a new `PypowsyblObservation` ;
5. either keep or destroy the variant.

Steps 3–5 are described in detail below.

## 2. Variants — the unit of "what if"

pypowsybl networks are stateful (current values on every bus / branch /
generator are mutable). To avoid corrupting the base state, every
hypothetical scenario lives in its own **variant**:

- `NetworkManager.BASE_VARIANT = "base"` — the clean, post-load,
  post-initial-LF state. Reset target.
- `nm.create_variant(name, from_variant=...)` — `O(1)` clone, copies
  on write.
- `nm.set_working_variant(name)` — switches the "active" variant. All
  subsequent reads and writes target it.
- `nm.remove_variant(name)` — drops the storage. Cannot remove `base`.
- `nm.register_kept_variant(name)` / `nm.sweep_kept_variants()` — the
  kept-variant registry + LRU backstop (see §2.1).

Lifecycle rules enforced by the codebase:

| Operation | Variant rule |
|---|---|
| `SimulationEnvironment.__init__` | LF on base variant; result cached. |
| `env.reset()` | restore base + re-run initial LF with `DC_VALUES`. |
| `obs.simulate(action)` | clone *current* obs variant → temp variant → apply + LF → discard (or keep + **register** if `keep_variant=True`). |
| `simulate_contingency(..., simulate_kwargs={"keep_variant": True, ...})` | clone from base → disconnect contingency lines → LF → return obs (variant kept on `obs._variant_id` so callers can branch off). Backend-agnostic since R4 (`utils.simulation`); the pypowsybl `keep_variant` / `fast_mode` flags are passed via `simulate_kwargs`. |
| Explicit cleanup | `BaselineContext.release()` frees the shared discovery baseline; every other keep-variant caller still releases via `nm.remove_variant(obs._variant_id)`. |

`obs.simulate` always restores the working variant to `base` in its
`finally` block — so a caller can chain simulations freely without
having to remember to reset.

### 2.1 Kept-variant registry + LRU backstop (R4)

`keep_variant=True` retains a variant beyond the `finally` block (the N-1
contingency observation, the shared discovery baseline, and each
prioritized-action state). These are operator-relevant states, released
explicitly under normal operation. To keep a **long-running service** that reuses
one `NetworkManager` across many analyses from accumulating them unbounded
(review finding C4), `obs.simulate(keep_variant=True)` also calls
`nm.register_kept_variant(variant_id)`. The registry is an insertion-ordered map
with an LRU backstop: once it exceeds `max_kept_variants` (default `256`, chosen
well above what any single analysis needs), the oldest retained variant that is
**neither the base nor the current working variant** is evicted. `remove_variant`
de-registers; `sweep_kept_variants()` clears them all. A single analysis never
trips the backstop; it only bounds growth across analyses.

## 3. Load flow — modes, parameters, default values

### 3.1 The four orthogonal knobs

| Knob | Values | Meaning |
|---|---|---|
| **AC vs DC** | `dc=True` / `dc=False` | full non-linear Newton-Raphson (`run_ac`) vs linear DC approximation (`run_dc`). DC has no reactive power and assumes \|V\|≈1 p.u.. |
| **Fast vs Slow** | `fast=True` / `fast=False` | when AC, *fast* keeps transformer & shunt voltage control ON but runs the tap-changer outer loop in `AFTER_GENERATOR_VOLTAGE_CONTROL` (far fewer iterations for the **same** currents); *slow* uses the provider-default incremental tap control (max fidelity). See § 3.3. |
| **Voltage init** | `PREVIOUS_VALUES` / `DC_VALUES` / `UNIFORM_VALUES` | seed for Newton-Raphson. `PREVIOUS_VALUES` warm-starts from the last converged state; `DC_VALUES` runs a DC LF first and uses its angles as seed. |
| **Provider parameters** | OpenLoadFlow-specific | iteration caps, solver scaling mode, slack-bus selector, etc. |

These are independent — every `run_load_flow(dc=, fast=, voltage_init_mode=)`
call selects one point in the four-dimensional space.

### 3.2 Default `lf.Parameters` (RTE-style)

Built in `NetworkManager._create_default_lf_parameters`:

```python
lf.Parameters(
    read_slack_bus=False,
    write_slack_bus=False,
    voltage_init_mode=lf.VoltageInitMode.PREVIOUS_VALUES,
    transformer_voltage_control_on=True,
    use_reactive_limits=True,
    shunt_compensator_voltage_control_on=True,
    phase_shifter_regulation_on=True,
    distributed_slack=True,
    dc_use_transformer_ratio=False,
    twt_split_shunt_admittance=True,
    provider_parameters={
        "useActiveLimits": "true",
        "svcVoltageMonitoring": "false",
        "voltageRemoteControl": "false",
        "writeReferenceTerminals": "false",
        "slackBusSelectionMode": "MOST_MESHED",
        "maxOuterLoopIterations": "100",   # raised from stock 20 — see § 3.6
    },
)
```

Hypotheses baked in:

- **Slack distribution**: `distributed_slack=True` with default
  `BalanceType.PROPORTIONAL_TO_GENERATION_P_MAX`. The slack mismatch is
  spread across generators proportionally to their `pmax`, not absorbed
  by a single slack bus.
- **Slack selection**: `slackBusSelectionMode=MOST_MESHED`. The slack
  bus is picked dynamically as the most-connected bus in the largest
  synchronous component, no need for `read_slack_bus`.
- **Reactive limits enforced**: `use_reactive_limits=True` — generators
  hit their `min_q` / `max_q` envelope, with PV → PQ switching.
- **Transformer / shunt / PST regulation ON**: outer loops adjust taps
  and compensator sections to match `target_v` setpoints.
- **Active limits ON**: `useActiveLimits=true` — generators clipped to
  `[pmin, pmax]` before slack distribution.
- **Active SVC voltage monitoring OFF**: avoids classifying SVCs as
  controlled buses when the data isn't reliable.
- **Voltage remote control OFF**: a generator regulating a remote bus
  only acts locally.
- **Two-winding transformer**: shunt admittance split between the two
  sides (`twt_split_shunt_admittance=True`).
- **DC transformer ratio**: `dc_use_transformer_ratio=False` — in DC LF
  the tap ratio is ignored (canonical DC approximation).

### 3.3 Fast vs slow — the tap-changer control mode (since v0.3.0.post1)

`run_load_flow(fast=True)` shallow-copies the params and switches only the
**transformer tap-changer voltage-control mode** — it does NOT disable any
control:

```python
provider = dict(self.lf_parameters.provider_parameters)
provider["transformerVoltageControlMode"] = "AFTER_GENERATOR_VOLTAGE_CONTROL"
params.provider_parameters = provider
```

Transformer and shunt voltage control both stay **on**. (Before v0.3.0.post1,
fast mode instead set `transformer_voltage_control_on = False` /
`shunt_compensator_voltage_control_on = False`, which was faster still but
*changed* the branch currents — an accuracy loss this release removes.) The
only difference from slow mode is now how the tap-changer outer loop runs:

- **slow (`fast=False`)** — the provider default,
  `IncrementalTransformerVoltageControl`: re-positions tap changers
  incrementally, re-solving the Newton inner loop on every outer iteration. On
  the French 400 kV grid a post-contingency AC LF needs **~57 Newton
  iterations (~4.6 s)**.
- **fast (`fast=True`)** — `AFTER_GENERATOR_VOLTAGE_CONTROL`: solves once with
  tap ratios frozen, then activates tap control and re-solves. Same case:
  **~20 iterations (~0.7 s)** — a ~6–7× speed-up for the **same**
  constrained-line current (measured 225.6 A vs 226.2 A, 0.3 %). Isolated
  knob-by-knob: 100 % of the slow/fast gap on this grid is the tap-changer
  mode; shunt and phase-shifter control cost nothing here.

Because fast mode keeps tap regulation on, it is **accuracy-preserving** — hence
it is now the default (`config.PYPOWSYBL_FAST_MODE = True`). Slow mode remains
the max-fidelity fallback (and is retried automatically when fast doesn't
converge — § 3.7).

### 3.4 Voltage init modes — when each is right

- `PREVIOUS_VALUES` (default for **warm starts**): use \|V\| / θ from the
  current variant state as Newton-Raphson seed. Converges in 2–4 iter
  on small perturbations. **Fragile** when the previous state is far
  from the next solution (e.g. after a topology change that moves a
  bus angle by 8°).
- `DC_VALUES` (default for **cold starts**, used in `_ensure_valid_state`
  and as fallback): run a fast DC LF first, use its bus angles as θ
  seed and \|V\|=1 p.u. as voltage seed. **Robust** to topology
  perturbations and to networks with no prior voltage state — at the
  cost of 1 extra DC LF (~50–100 ms on the French grid).
- `UNIFORM_VALUES`: \|V\|=1 p.u., θ=0. Worst seed, only kept for
  pathological cases.

### 3.5 The dual fallback in `_run_ac_with_init_fallback`

If the initial seed is `PREVIOUS_VALUES`, the helper retries with
`DC_VALUES` on **two distinct failure modes**:

1. **Synchronous `PowsyblException`** — e.g.
   `"Voltage magnitude is undefined for bus '.A.ZA 6_0'"` when no
   previous values exist on that bus (commit `22e8a39e`, v0.2.0).
2. **Non-converged returned status** — `ComponentResult.status` is
   `FAILED` ("Unrealistic state" reached by OpenLoadFlow's voltage-control
   consistency check), `MAX_ITERATION_REACHED`, `SOLVER_FAILED`, etc.
   The Java side does **not** raise in this case — it returns a result
   object with a bad status (commit added in v0.2.2.post2).

Both fall back to a one-shot retry with `DC_VALUES`. If the retry also
fails, the bad result is propagated up.

When the initial seed is **already** `DC_VALUES`, the fallback does
nothing (there's no further seed to try) and the status / exception
propagates as-is. This prevents infinite fallback loops.

### 3.6 Outer-loop cap and why we raised it

Default OpenLoadFlow caps:

| Parameter | Stock default | Our default |
|---|---|---|
| `maxNewtonRaphsonIterations` | 15 | 15 (unchanged) |
| `maxOuterLoopIterations` | 20 | **100** (since v0.2.2.post2) |

The outer loops (transformer VC, shunt VC, phase-shifter regulation,
incremental shunt control, area interchange control, reactive limits)
iterate **on top of** the Newton-Raphson inner loop. On the French
400 kV grid after a `node_merging` action, the
`IncrementalTransformerVoltageControl` outer loop needs ~40–50
iterations to settle (because two tap-changing 220/63 kV transformers
in parallel must rebalance their Q after the coupler closes). The stock
20-iteration cap was triggering `MAX_ITERATION_REACHED` even after a
correct DC_VALUES seed. 100 leaves a comfortable margin with no
measurable cost on the normal warm-start path (which converges in
single-digit outer iterations).

This cap governs the **slow** (`IncrementalTransformerVoltageControl`) path.
Fast mode's `AFTER_GENERATOR_VOLTAGE_CONTROL` (§ 3.3) settles the tap changers
in ~20 Newton iterations well under the cap, so the 100 ceiling is effectively
a slow-mode-only safety margin since v0.3.0.post1.

### 3.7 Sequence inside `run_load_flow`

```text
run_load_flow(dc=False, fast=True, voltage_init_mode=None)
│
├── if dc → lf.run_dc(network) (single linear LF, no retry).
│
└── AC path
    ├── if fast: copy params; provider transformerVoltageControlMode=
    │            AFTER_GENERATOR_VOLTAGE_CONTROL (tap & shunt control stay ON)
    │
    ├── attempt #1: _run_ac_with_init_fallback(params)
    │    ├── try lf.run_ac(network, parameters=params)
    │    │    └── if Exception and init=PREVIOUS_VALUES → retry DC_VALUES
    │    └── on success: if status != CONVERGED and init=PREVIOUS_VALUES
    │                    → retry DC_VALUES
    │
    └── if attempt #1 still not CONVERGED → retry slow mode with the
         original (unmuted) lf_parameters, same fallback logic
```

So the **full retry tree from a fast / PREVIOUS_VALUES call** has up to
**four pypowsybl calls** in the worst case:

```text
1. fast PREVIOUS_VALUES        ← initial
2. fast DC_VALUES              ← if exception OR bad status
3. slow PREVIOUS_VALUES        ← if (1)+(2) still bad
4. slow DC_VALUES              ← if exception/bad status on (3)
```

In practice the warm-start case stops at (1) in a single AC call.

### 3.8 The overflow graph in DC (`USE_DC_FOR_OVERFLOW_GRAPH`)

The overflow graph only needs the flow change caused by cutting the
overloaded lines. With `USE_DC_FOR_OVERFLOW_GRAPH` alone, the N-1 observation
is solved in AC while the graph runs in DC, and the two cannot be compared
directly. Their difference would carry the AC/DC gap on every branch: DC has
no losses, so its distributed slack spreads the AC losses over the generators.
`OverflowSimulator._solve_after_cut` therefore solves the N-1 state in DC
before the cut and after it, and applies that DC transfer on the AC base
flows: two DC solves instead of one AC solve. When the observation is itself
solved in DC (`USE_DC_LOAD_FLOW`, or the divergence fallback, both of which
set `NetworkManager._default_dc`), base and cut are already consistent and
the cut is solved once.

**When the cut does not converge in AC**, `run_analysis_step2_graph` builds the
graph in DC too, from an N-1 state solved in DC (`switch_to_dc`). Only the
graph: it then puts the study back in its own mode
(`reset_loadflow_mode_to_baseline`), even if the graph failed, and the context
keeps the N and N-1 states of step 1. The actions are scored and assessed on
those. A DC state has no current: every loading reads 0 in it.

### 3.9 The state after the cut, solved once (`SolvedCut`)

Step 2 needs the state of the grid once the overloaded lines are open, on top
of the contingency, twice:

- `PypowsyblBackend.check_simu_overloads` checks that it converges and loses no
  load, before anything is built on it;
- the overflow graph reads its flows and its loadings.

`OverflowSimulator.solve_cut` solves it for both, on a variant of the base
network that it drops before returning. The check keeps the result, a
`SolvedCut`, and `PypowsyblBackend.build_overflow_graph` hands it to the graph's
simulator. A `SolvedCut` names what was solved: the observation, the lines, AC
or DC, `fast_mode`. `solve_cut` returns the one it was given only when all four
match, and solves anything else:

| Case | Why it is another state |
|------|------------------------|
| `extra_lines_to_cut_ids` | the graph cuts more lines than the check |
| `USE_DC_FOR_OVERFLOW_GRAPH` alone | AC check, DC graph (§ 3.8) |
| divergence fallback (`switch_to_dc`) | the observation is a new one, solved in DC |
| lines back from maintenance | the general check closes them (`utils.simulation.check_simu_overloads`), the graph leaves them open |

The result is taken once: the next check, or the graph, forgets it. A cut that
did not converge is handed over too, with every flow at 0, for
`DO_FORCE_OVERLOAD_GRAPH_EVEN_IF_GRAPH_BROKEN_APART`.

### 3.10 A transformer with both ends on one node (`complete_loop_flows`)

Closing a coupler in parallel with a phase shifter puts both ends of the phase
shifter on one node. OpenLoadFlow leaves such a branch out of its equations and
gives it no flow: NaN, which an observation reads as 0. The coupler
short-circuits it instead. With `V` the voltage of the node and `a = rho·e^{jα}`
the ratio at the current tap, the loop carries `V·|a − 1| / |r + jx|`, often
more than the limit of the transformer.

`run_load_flow` ends with `complete_loop_flows` (`pypowsybl_backend/loop_flows.py`)
when it converged. It computes the flows of these transformers and writes them on
the network, where the observations and the caller's diagrams read them. In DC,
the active power only, at nominal voltage: a cut solved in DC on an AC state
(§ 3.8) must find the same loop on both sides. The check is one read of the
transformers, 0.4 to 2.4 ms per load flow.

No other flow changes. What stays approximate:

- **The consumption of the loop**, mostly reactive, is not returned to the load
  flow, so the voltage and the current are a little high. Against a load flow
  that keeps the coupler apart, on every merge of a large grid that loops a
  transformer (17 voltage levels):

  | Loading of the transformer | Error on it | Error on the other branches |
  |---|---|---|
  | up to its limit | 0.4 point at most | 2.3 points at most |
  | one to three times | 0.2 to 5 % too high | 0.4 to 30 points |
  | beyond | 24 to 100 % too high | 40 points and more |

  A transformer without a limit does not warn: next to a loop of 7,800 A, the
  other branches are off by up to 9 points.

- **A line** in this position stays without flow: only its own charging would run
  through it.
- **A transformer without impedance** stays without flow: nothing limits the
  current.

## 4. `obs.simulate(action)` — the canonical action simulation

Signature:

```python
obs.simulate(
    action,           # PypowsyblAction or combined action
    time_step=0,      # accepted for grid2op compat; ignored
    keep_variant=False,
    fast_mode=True,   # ← drives the `fast=` knob of run_load_flow
) -> (new_obs, reward, done, info)
```

Algorithm (`pypowsybl_backend/observation.py:simulate`):

1. **Pick variant name**: deterministic when `keep_variant=False`
   (so concurrent simulations can't collide), monotonic counter when
   `keep_variant=True` (so the caller's reference doesn't get reused).
2. **Clone** the current observation's variant
   (`from_variant=self._variant_id`, falling back to base when `None`).
3. **Switch** the working variant to the new variant.
4. **Apply** the action via `action.apply(nm)` — this calls into
   pypowsybl topology mutators (`set_bus`, `connect`, `disconnect`,
   `set_gen_p`, `set_load_p`, tap-changer position, …).
5. **Run** `nm.run_load_flow(fast=fast_mode)` — defaults to `fast=True`.
6. **Status check** — if status != CONVERGED, push the failure into
   `info["exception"]` and set `done=True`. The returned observation
   is still built (with NaN where the LF didn't write a value), so the
   caller can inspect partial state.
7. **Build a new observation** — vectorised refresh of branch / bus /
   gen / load arrays from the post-LF network state.
8. **Restore** the working variant to base in `finally` — and remove
   the temp variant unless `keep_variant=True`.

Return tuple:

- `new_obs` — fresh `PypowsyblObservation` (or NaN-filled when LF
  failed).
- `reward` — always `0.0`. Reserved for grid2op API compat.
- `done` — `True` only if the LF didn't converge or an exception was
  thrown during apply / LF.
- `info` — `{"exception": [<list of exceptions / strings>]}`. Empty
  list on success.

### 4.1 `keep_variant` semantics

Default is `keep_variant=False`. The temp variant is removed in the
`finally` block.

`keep_variant=True` leaves the variant alive and stamps its id on the
returned observation as `obs._variant_id`. Used by:

- `simulate_contingency_pypowsybl` — the N-1 baseline used by the
  analysis pipeline (step 1 stores it on
  `context["obs_simu_defaut"]`).
- `discoverer` candidate evaluation, where each candidate action gets
  its own kept variant during the optimisation loop.

Caller is responsible for cleanup — `nm.remove_variant(obs._variant_id)`
when done (the shared discovery baseline uses `BaselineContext.release()`).
Leaks are detectable via `nm.network.get_variant_ids()`, and since R4 the
kept-variant registry + LRU backstop (§2.1) bounds any that slip through across
analyses.

### 4.2 Opening and closing a branch

An order at both ends — `disco_…` / `reco_…`, the contingency, the lines cut for
the overflow graph — goes through `pypowsybl_backend/branch_switching.py`:

1. `update_lines(connected1=…, connected2=…)` first. pypowsybl operates the
   breakers, and none marked fictitious since its 1.16; it says nothing of an end
   without one (a tap, a foreign substation, a load break switch).
2. **Opening**: a branch still connected at both ends gets the switches next to it
   opened, at both ends. One open end is enough: the line carries nothing, and
   the other end is left as it is. Opening it too moves the loading of the other
   branches by 0.32 point at most (24 lines of a detailed 400/225 kV grid).
3. **Closing**: an end still open is linked to the nearest busbar section — the
   way with the fewest switches to close, then the shortest.
4. A branch that has no switch at all is reported (`Warning: branch …`).

A topology action that lists its `switches` operates those, and nothing else. An
order at one end only is left to pypowsybl.

## 5. Contingency simulation (`utils.simulation.simulate_contingency`)

> **R4 note.** The grid2op and pypowsybl simulation helpers were unified into a
> single backend-agnostic `utils/simulation.py` module; the old
> `simulate_contingency_pypowsybl` is gone. The pypowsybl behaviour is expressed
> by passing `simulate_kwargs={"keep_variant": True, "fast_mode": fast_mode}`; the
> pipeline invokes it through `PypowsyblBackend.simulate_contingency`, which fills
> those kwargs from constructor `fast_mode` state.

Wraps `obs.simulate` with the contingency model:

1. Build an action that disconnects every line in `lines_defaut`
   (the contingency) plus the maintenance reconnection action
   `act_reco_maintenance` if provided.
2. Run `obs.simulate(combined, keep_variant=True, fast_mode=fast_mode)`
   from the **N-state** observation.
3. Return the resulting **N-1 (or N-K)** observation.

The `act_reco_maintenance` action is built by
`get_maintenance_timestep_pypowsybl`. It re-connects any line that was
intentionally disconnected at the snapshot time (planned outage) and
that should be **available** for the recommender to suggest as a
reconnection action. Passed as part of the same combined action so a
single LF computes both effects.

`fast_mode` defaults to `True` for performance; the
`PYPOWSYBL_FAST_MODE` global config is consulted in
`expert_op4grid_recommender.main.run_analysis` to set this default.

## 6. Action simulation in the analysis pipeline

The analysis flow uses layered entry points, all in the unified
`utils/simulation.py` and reached through the `SimulationBackend` (R1) so the
backend difference is a parameter, not a forked module (R4):

| Function | Role |
|---|---|
| `simulate_contingency(env, obs, lines_defaut, ..., simulate_kwargs)` | Build the N-1 observation that is the **baseline** for every candidate action. Called once per (timestep, contingency). |
| `compute_baseline_simulation(...)` | Compute the shared baseline once (contingency + maintenance); returns `(baseline_rho, obs_baseline)`. The kept `obs_baseline` is what pypowsybl candidates branch from. |
| `check_rho_reduction_with_baseline(branch_obs, ..., *, reapply_contingency, simulate_kwargs)` | Simulate a candidate against the baseline and report whether every monitored rho dropped. Used by the discoverer (candidate filtering) and by `reassess_prioritized_actions`. |

### 6.1 The explicit backend contract (`BaselineContext`, `reapply_contingency`)

Before R4 the two backends had **opposite first-argument contracts** for
`check_rho_reduction_with_baseline`, hidden behind identical signatures in two
forked modules — the seam that bred the C-diag bug. They are now explicit:

- **grid2op** — `reapply_contingency=True`: the candidate is simulated as
  `action + act_defaut + act_reco_maintenance` from the **healthy N-state**
  (grid2op re-applies the contingency itself). `simulate_kwargs = {}`.
- **pypowsybl** — `reapply_contingency=False`: the candidate is simulated as
  **only** `action` on top of the already-contingency-applied kept variant
  (`obs_baseline`). `simulate_kwargs = {"fast_mode": …}`.

`DiscovererBase._get_simulation_baseline()` builds a single
`BaselineContext(act_defaut, baseline_rho, obs_baseline, branch_obs)` per run —
the baseline load flow runs **once** and is shared across all eight discovery
families (review P1) — and `_release_simulation_baseline()` frees its retained
variant at the end of `discover_and_prioritize` (review C4). The context iterates
as `(act_defaut, baseline_rho, branch_obs)`, so the injection mixins unpack it
like the previous tuple.

All entry points call `obs.simulate(action, **simulate_kwargs)` and thread the
`actual_fast_mode` resolved at the top of `run_analysis`:

```python
if fast_mode:                             # explicit CLI/API override
    actual_fast_mode = True
else:
    actual_fast_mode = (
        config.PYPOWSYBL_FAST_MODE if fast_mode is None else fast_mode
    )
```

So a caller can force fast mode for an entire analysis run, or rely
on the global default (`config.PYPOWSYBL_FAST_MODE`, default `True` since
v0.3.0.post1 — fast mode is accuracy-preserving, see § 3.3).

**Reassessment parallelism only runs when it pays.** The per-action
reassessment (`utils/reassessment.py`) can re-simulate the prioritized actions
across worker threads, each on a private copy of the network. Before its first
action, that path pays a tax the serial path never pays: the N-1 variant is
serialised to a binary buffer on one thread, then every worker loads its copy,
builds a fresh `SimulationEnvironment` (whose `_ensure_valid_state` baseline LF
runs in fast mode since v0.3.0.post1 — ~4.6 s → ~0.7 s per worker) and its
baseline observation. Measured on the full-France grid (Vendée case
`MERLAL62SOULL`, ~1 s per action in fast and slow mode alike, 20-core host):

| Reassessment, 15 actions | Time | Peak RSS |
|---|---|---|
| serial | 14.9 s | 2.95 GB |
| 2 workers | 22.0 s | 4.97 GB |
| 4 workers | 20.0 s | 8.0 GB |
| 10 workers | 25.1 s | 9.2 GB |

The buffer takes 7.5-8.5 s, the copies 5.7 s (2 workers) to 13-15 s (10:
they load concurrently but contend), and every LF slows down 1.1x (2 workers)
to 2.8x (10). Parallel lost at every count this case produces (up to 21
prioritized actions) and only broke even at 6 actions per worker: 24 actions
on 4 workers took 23.4 s against 24.0 s serially, with an 8.8 GB peak against
3.4 GB. On the small test grid the per-action work is Python-bound (GIL), and
parallel never broke even (28 actions: 0.67 s serial, 0.73-2.0 s parallel). So, in auto mode, `_should_parallelize_reassessment` engages the
pool only when it reaches the container-aware core threshold
(`REASSESSMENT_MIN_PARALLEL_CORES` / `EXPERT_OP4GRID_MIN_PARALLEL_REASSESS_WORKERS`)
**and** every worker gets at least `_MIN_ACTIONS_PER_WORKER` (6) actions, in
fast and slow mode alike (until 0.3.4 this second rule applied in fast mode
only, so a slow-mode analysis on a many-core host always took the 10-worker
path). Realistic action counts (10-20) therefore stay serial.

The pool is also capped, forced (`REASSESSMENT_PARALLEL=True`) or not, by
`REASSESSMENT_MAX_WORKERS` (default 10, `1` = always serial) and by the
available memory: `_available_memory_bytes` reads `MemAvailable` and, in a
container, the cgroup limit minus the usage; the copies may take half of it,
at `_estimate_worker_memory_bytes` each: 160x the binary buffer plus 64 MB.
The binary format is compact: France serialises to 7.5 MB but costs 0.7-1.25 GB
per worker, which the estimate puts at ~1.25 GB. When that cap brings the pool below the gate, the
reassessment runs serially. The copies outlive the reassessment: each
action's observation keeps the copy it was simulated on, so they are held as
long as the analysis result.

**Why private copies, not one shared network.** One network whose variants
are solved concurrently would need no copy. pypowsybl can load a network with
`allow_variant_multi_thread_access=True`, and `lf.run_ac_async(network,
variant_id=…)` then solves its variants on Java threads, bit-identically. On
France, 15 line-outage variants with the pipeline's slow-mode parameters took
13.2 s one after the other, 4.1 s four at a time and 2.5 s all at once.
pypowsybl rules this out here, up to 1.16.1 (the latest release) and its main
branch as of November 2026, for two reasons:

- The flag can only be set when the network is loaded.
- On such a network, a Python thread other than the main one cannot work.
  Each of its native calls runs on a fresh Java thread (`GraalVmGuard` attaches
  the thread to the GraalVM isolate for the call and detaches it after), so
  the working variant set by `set_working_variant` is gone by the next call
  ("Variant index not set for current thread").

Co-Study4Grid runs both analysis steps in Starlette's threadpool, so neither
a flagged main network nor a flagged copy can be driven from there. Without
the flag, `run_ac_async` races on the global working variant and returns
wrong currents. The design becomes possible if pypowsybl keeps its isolate
thread attached for the life of a Python thread, or takes a variant id on its
getters and updaters (tracked in marota/Expert_op4grid_recommender#8).

**Other processes.** Load flows run in separate processes do not share a Java
heap, whose garbage collection stops every thread of a process: they slow one
another down much less than threads do. The library starts none, but lets the
application simulate the actions its own way. `context["simulate_actions"]`, set
before the discovery, is a generator called with `(actions, simulate_here, start,
fast_mode)`; it yields `(observation, info)` for each action, in their order
(`SimulateActions` in `utils/reassessment.py`). The parallel path above is then
left aside. Three pieces make it possible to simulate elsewhere:

- An action can be pickled.
- `obs.solved_state()` gives the arrays an observation holds, without the
  network.
- `SolvedElsewhere(start, action, state)` rebuilds the observation beside the
  main network. Its variant is only solved there, from `start`, when
  `_variant_id` is read: an action's card does not need it, its diagram does.

The results are the same to the last bit provided the other process reached the
N-1 state by the same steps — network loaded, N load flow, contingency load
flow —, since the load flow of an action starts from that state. A copy through
the binary buffer is not enough: on the small test grid, it moves the last
digit of some loadings.

**One run for all the actions.** `grouped_simulations`
(`pypowsybl_backend/grouped_simulation.py`) is such a generator, for a host that
has room for no other process: one pypowsybl security analysis solves all the
actions. The network is handed over to the load flow once instead of once per
action, the N-1 state is solved once, and each action starts from it. Set it as
it is: `context["simulate_actions"] = grouped_simulations`.

- **The run.** A security analysis simulates actions after a contingency only,
  and the lost line cannot be one: the actions start from the N-1 state, where it
  is out already. The contingency is a closed switch that leads nowhere, such as
  the disconnector of that line. Each action is an operator strategy: what it
  changes on a copy of the N-1 state (switches, loads, targets, taps), read there
  and undone.
- **What the run gives.** The flows of the branches and the voltages. Who is on
  which node is read on that copy, and the output of each generator follows from
  the rule of the load flow: the imbalance shared out in proportion to the maximum
  power, within the limits. The reactive power of the generators is unknown
  (`gen_q` is NaN).
- **The states come one after the other** once the run is over: each one is handed
  over as soon as it is read, and the nodes are read again in the voltage levels
  its action changes only.
- **Its precision.** `simulate` stops once production and consumption balance
  within 1 MW, which leaves a loading up to 0.08 point off. The run goes on to
  0.01 MW, and solves the equations a hundred times closer (`PRECISION`): with the
  default, the opening of a coupler could leave the power of a line 0.15 MW off,
  0.4 point on a small one.
- **What is left to `simulate`**, for one action: its load flow does not converge,
  it cuts off a part of the grid or brings one back, it connects or disconnects a
  load or a generator, it puts both ends of a transformer on one node (§ 3.10), it
  starts or stops a generator that holds the voltage, or the powers of a voltage
  level do not add up within 1 MW. For all of them: DC, a grid where
  more than five tap changers or shunts regulate, a run whose N-1 state is not the
  one of the study, or three actions or fewer, which take no longer one by one.
- **The diagrams.** The states are `SolvedElsewhere`: the variant of an action is
  solved when a diagram reads it, then takes the values of the run, so that the
  diagram and the card agree.

The states were compared with those of `simulate` in Co-Study4Grid, on 183
contingencies of 15 grids (400/225 kV France, detailed or not, and Europe). The
run took 2,552 of their 2,582 actions, and each leaves the grid in the same
topology, with the same lines overloaded. A loading differs by 0.08 point at most
(median 0.002), on the lines above 50 %. A line that close to its threshold can end
on the other side: it happened once in the 1,566 cards of the app compared since,
at 95.0001 % against 94.9999.

An action whose load flow does not converge on its own can converge in the run,
which starts from the N-1 state, with its generators already at their reactive
limits: 2 actions of 2,134 on the detailed French grids. Their active flows move
as they do in a load flow without the reactive limits, which converges.

## 7. Thermal limits & overload calculation

### 7.1 Sources

`SimulationEnvironment._load_thermal_limits` resolves thermal limits in
this order:

1. Caller-supplied `thermal_limits` dict.
2. Caller-supplied `thermal_limits_path` JSON.
3. `NetworkManager.get_thermal_limits()` — extracted from the
   pypowsybl Network's `permanent_limit` on each branch's `apparent`
   or `current` limits.

The dict is then **multiplied by the threshold** `threshold_thermal_limit`
(default 1.0; the analysis pipeline passes
`config.MONITORING_FACTOR_THERMAL_LIMITS`, default `0.95`).

### 7.2 Overload detection (rho)

`PypowsyblObservation.rho` = `I / I_max` per branch, where
`I = max(\|I_or\|, \|I_ex\|)` and `I_max = thermal_limits[branch_id]`.

A branch is considered **overloaded** when `rho > 1` (after monitoring
factor).

### 7.3 Pre-existing overload filter

`config.PRE_EXISTING_OVERLOAD_WORSENING_THRESHOLD` (default `0.02`,
i.e. 2 %) governs when a remedial action's impact on a pre-existing
overload is counted as "worsening". An action that lifts
`rho_civauy711` from 4.34 to 4.345 is **not** flagged as worsening.

## 8. Hypotheses that the pipeline does NOT model

- **Dynamic / transient stability**: every LF is **steady-state**. No
  rotor angle dynamics, no fault clearing time, no protection
  responses.
- **Frequency response**: distributed slack absorbs imbalances
  instantaneously and proportionally to `pmax`. No primary frequency
  control timeline.
- **HVDC dynamics**: `acDcNetwork`-style emulation is supported (see
  `provider_parameters`) but every HVDC link is at steady-state
  setpoint within a single LF.
- **Probabilistic outages**: contingencies are deterministic — the
  caller specifies the set of lines to open.
- **Time evolution**: a single LF is one timestep. Multi-period
  analysis is achieved by re-loading separate snapshots.
- **Operational constraints beyond limits**: bus voltages outside
  nominal ranges, reactive reserves below regulatory floors, etc.,
  are not enforced. The pipeline only flags **branch rho > 1**.

## 9. Available "modes" — cheat-sheet

| Mode | Knobs | When | Trade-off |
|---|---|---|---|
| **Default AC fast** | `dc=False, fast=True, init=PREVIOUS_VALUES` | every `obs.simulate(...)` and every analysis call by default | quickest AC; tap & shunt control stay on via `AFTER_GENERATOR_VOLTAGE_CONTROL` — same currents as slow. |
| **AC slow** | `dc=False, fast=False, init=PREVIOUS_VALUES` | falls back here automatically when fast didn't converge | incremental tap-changer outer loop; ~6–7× slower per LF on large grids; converges the last hard cases. |
| **AC + DC seed** | `dc=False, init=DC_VALUES` | falls back here when PREVIOUS_VALUES failed (exception OR bad status); also used for the initial LF in `_ensure_valid_state` | robust to topology perturbations and cold starts; +1 internal DC LF. |
| **DC LF** | `dc=True` | direct `nm.run_load_flow(dc=True)` calls in the recommender for screening, or via the analysis CLI `--use-dc`. | linear, no reactive, ignores tap ratios; converges almost always; not suitable for thermal overloads close to limits. |
| **Initial LF** | `dc=False, fast=True, init=DC_VALUES` (forced) | every `__init__` / `reset()` of `SimulationEnvironment._ensure_valid_state` | establishes a converged baseline only (accurate per-action LFs run separately), so runs fast; avoids the spurious "Voltage magnitude is undefined" warning + retry. |

## 10. Cross-references

- `expert_op4grid_recommender/pypowsybl_backend/network_manager.py` —
  `run_load_flow`, `_run_ac_with_init_fallback`,
  `_create_default_lf_parameters`.
- `expert_op4grid_recommender/pypowsybl_backend/observation.py:simulate`
  — the `obs.simulate` entry point.
- `expert_op4grid_recommender/pypowsybl_backend/simulation_env.py:_ensure_valid_state`
  — the initial-LF policy.
- `expert_op4grid_recommender/config.py` — `PYPOWSYBL_FAST_MODE`,
  `MONITORING_FACTOR_THERMAL_LIMITS`,
  `PRE_EXISTING_OVERLOAD_WORSENING_THRESHOLD`.
- `expert_op4grid_recommender/main.py:run_analysis` — `actual_fast_mode`
  resolution; pipeline-level `fast_mode` propagation.
- `expert_op4grid_recommender/utils/reassessment.py` —
  `_should_parallelize_reassessment` (core + actions-per-worker gate),
  `_MIN_ACTIONS_PER_WORKER`, `_memory_worker_cap` /
  `_available_memory_bytes` (memory cap), `_max_reassessment_workers`
  (`REASSESSMENT_MAX_WORKERS`).
- `docs/release-notes/v0.2.2.post2.md` — rationale for the
  outer-loop cap bump and the non-converged-status fallback.
- `docs/release-notes/v0.3.0.post1.md` — fast mode = AFTER_GENERATOR tap
  control (accuracy-preserving) + the fast-mode-aware reassessment gate.
- `tests/test_initial_lf_voltage_init_mode.py` — guards
  `_ensure_valid_state` seed.
- `tests/test_reassessment_parallel_gate.py` — guards the parallel/serial
  gate, the actions-per-worker rule, `REASSESSMENT_MAX_WORKERS` and the
  memory cap end to end; `tests/test_reassessment_parallelism.py` — the
  container-aware CPU and memory detection.
- `tests/test_lf_fallback_non_converged.py` — guards the four retry
  branches and the bumped outer-loop default.
