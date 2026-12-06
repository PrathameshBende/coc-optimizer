# optimizer/exact_scheduler.py
"""CP-SAT scheduler.

Model notes
-----------
* Time unit is one minute (all CoC timers are minute-granular); in/out values are seconds.
* Identical machines (e.g. 5 builders) are modelled with a single cumulative
  constraint instead of one optional interval per (task, machine). That removes
  the machine-symmetry blow-up; concrete builder numbers are assigned afterwards
  with an interval-colouring pass, which is always feasible for a valid
  cumulative schedule.
* Tasks already in progress (`locked`) are fixed at t=0; ones the widget knows
  about stay on the builder they are actually running on.
* Lexicographic objective, solved in three phases:
    1. overall makespan (time until *everything* is maxed)
    2. sum of per-pool finish times (builders / lab / pets each finish ASAP —
       the overall makespan is usually pinned by the lab, which used to leave
       builder order effectively random)
    3. sum of task end times (get upgrades done early, sensible "next" order)
"""
import math
import time
from collections import defaultdict
from ortools.sat.python import cp_model
from models import Task, TaskSchedule, ResourceType

UNIT = 60  # seconds per model time unit


def _u(seconds: int) -> int:
    return int(math.ceil(max(0, seconds) / UNIT))


class ProgressCallback(cp_model.CpSolverSolutionCallback):
    def __init__(self, label: str, target_gap: float, scale: float = 1.0, unit_name: str = "d"):
        super().__init__()
        self.label = label
        self.start_time = time.time()
        self.last_update = 0.0
        self.solution_count = 0
        self.target_gap = target_gap
        self.scale = scale
        self.unit_name = unit_name

    def on_solution_callback(self):
        self.solution_count += 1
        ub = self.ObjectiveValue()
        lb = self.BestObjectiveBound()
        gap = ((ub - lb) / ub * 100) if ub > 0 else 0.0
        now = time.time()
        if gap <= self.target_gap:
            print(f"\r  [{self.label}] gap {gap:.2f}% ≤ {self.target_gap}% after {now - self.start_time:.1f}s — done.      ", flush=True)
            self.StopSearch()
            return
        if now - self.last_update < 1.0:
            return
        self.last_update = now
        print(f"\r  [{self.label}] {now - self.start_time:5.1f}s | best {ub / self.scale:9.1f}{self.unit_name}"
              f" | bound {lb / self.scale:9.1f}{self.unit_name} | gap {gap:5.2f}% | sols {self.solution_count}",
              end="", flush=True)


def _sanitize_locked(machine_counts, tasks):
    """Keep at most `capacity` locked tasks per pool and one per pinned machine."""
    by_pool = defaultdict(list)
    for t in tasks:
        if t.locked:
            by_pool[t.resource].append(t)
    for pool, locked in by_pool.items():
        cap = machine_counts.get(pool, 1)
        used_machines = set()
        # Widget-tracked (machine-pinned) first, then game timers.
        locked.sort(key=lambda t: (t.machine is None, t.duration))
        kept = 0
        for t in locked:
            if t.machine is not None and (t.machine in used_machines or t.machine > cap):
                t.machine = None
            if kept >= cap:
                print(f"⚠️  More in-progress {pool.value} tasks than machines; unlocking {t.id}")
                t.locked, t.machine, t.source = False, None, None
                continue
            if t.machine is not None:
                used_machines.add(t.machine)
            kept += 1


def solve_exact(machine_counts: dict[ResourceType, int], tasks: list[Task],
                time_limit_seconds: int = 60, target_gap: float = 0.5,
                blockers: list[tuple[ResourceType, int, int]] = (),
                workers: int = 8) -> list[TaskSchedule]:
    """blockers: (pool, machine 1-based, busy_seconds) for machines busy with something
    that isn't a schedulable task (e.g. a stale widget entry)."""
    if not tasks:
        return []

    _sanitize_locked(machine_counts, tasks)
    task_ids = {t.id for t in tasks}
    dur = {t.id: max(1, _u(t.duration)) if not (t.locked and t.duration <= 0) else 0 for t in tasks}
    horizon = sum(dur.values()) + max((_u(t.release_time) for t in tasks), default=0) + \
        max((_u(b[2]) for b in blockers), default=0) + 1

    model = cp_model.CpModel()
    starts, ends, intervals = {}, {}, {}
    for t in tasks:
        s = model.NewIntVar(0, 0 if t.locked else horizon, f"s_{t.id}")
        e = model.NewIntVar(0, horizon, f"e_{t.id}")
        intervals[t.id] = model.NewIntervalVar(s, dur[t.id], e, f"i_{t.id}")
        starts[t.id], ends[t.id] = s, e
        if t.release_time > 0 and not t.locked:
            model.Add(s >= _u(t.release_time))

    for t in tasks:
        if t.locked:
            continue
        for d in t.deps:
            if d in task_ids:
                model.Add(ends[d] <= starts[t.id])

    pools = defaultdict(list)
    for t in tasks:
        pools[t.resource].append(t)

    blocker_iv = defaultdict(list)
    for i, (pool, _m, busy) in enumerate(blockers):
        if _u(busy) > 0:
            blocker_iv[pool].append(model.NewIntervalVar(0, _u(busy), _u(busy), f"blk_{i}"))

    pool_end = {}
    for pool, ptasks in pools.items():
        cap = machine_counts.get(pool, 1)
        ivs = [intervals[t.id] for t in ptasks] + blocker_iv[pool]
        if cap == 1:
            model.AddNoOverlap(ivs)
        else:
            model.AddCumulative(ivs, [1] * len(ivs), cap)
        pe = model.NewIntVar(0, horizon, f"pool_end_{pool.value}")
        model.AddMaxEquality(pe, [ends[t.id] for t in ptasks])
        pool_end[pool] = pe

    makespan = model.NewIntVar(0, horizon, "makespan")
    model.AddMaxEquality(makespan, list(pool_end.values()))

    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = workers
    deadline = time.time() + time_limit_seconds
    best_status = None
    day = 86400 / UNIT

    def run_phase(label, objective, share, scale, unit_name, cap=None):
        nonlocal best_status
        remaining = deadline - time.time()
        if remaining <= 0.5:
            return False
        budget = remaining * share
        if cap is not None:
            budget = min(budget, cap)
        solver.parameters.max_time_in_seconds = max(1.0, budget)
        model.Minimize(objective)
        cb = ProgressCallback(label, target_gap, scale, unit_name)
        status = solver.Solve(model, cb)
        print()
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return False
        best_status = status
        # Warm-start the next phase from this solution.
        model.ClearHints()
        for t in tasks:
            model.AddHint(starts[t.id], solver.Value(starts[t.id]))
        return True

    if not run_phase("1/3 makespan", makespan, 0.4, day, "d"):
        raise RuntimeError("Solver failed to find a feasible schedule.")
    sol = {t.id: (solver.Value(starts[t.id]), solver.Value(ends[t.id])) for t in tasks}
    model.Add(makespan <= solver.Value(makespan))

    pool_sum = sum(pool_end.values())
    if run_phase("2/3 pool finish", pool_sum, 0.5, day, "d"):
        sol = {t.id: (solver.Value(starts[t.id]), solver.Value(ends[t.id])) for t in tasks}
        for pool, pe in pool_end.items():
            model.Add(pe <= solver.Value(pe))

    n = max(1, len(tasks))
    if run_phase("3/3 early finish", sum(ends.values()), 1.0, n * day, "d avg",
                 cap=max(10.0, 0.4 * time_limit_seconds)):
        sol = {t.id: (solver.Value(starts[t.id]), solver.Value(ends[t.id])) for t in tasks}

    return _assign_machines(machine_counts, tasks, sol, blockers)


def _assign_machines(machine_counts, tasks, sol, blockers):
    """Interval colouring: give every task a concrete machine number."""
    out = []
    by_pool = defaultdict(list)
    for t in tasks:
        by_pool[t.resource].append(t)

    for pool, ptasks in by_pool.items():
        cap = machine_counts.get(pool, 1)
        free_at = [0] * (cap + 1)          # 1-based
        last_chain = [None] * (cap + 1)
        for p, m, busy in blockers:
            if p == pool and 1 <= m <= cap:
                free_at[m] = max(free_at[m], _u(busy))

        def chain(tid):  # "dataId_level_instance" -> "dataId_instance"
            parts = tid.split("_")
            return f"{parts[0]}_{parts[-1]}" if len(parts) >= 3 else tid

        order = sorted(ptasks, key=lambda t: (sol[t.id][0], t.machine is None, sol[t.id][1]))
        for t in order:
            s, e = sol[t.id]
            if t.machine is not None and free_at[t.machine] <= s:
                m = t.machine
            else:
                free = [k for k in range(1, cap + 1) if free_at[k] <= s]
                if not free:  # should not happen with a valid cumulative schedule
                    free = [min(range(1, cap + 1), key=lambda k: free_at[k])]
                same = [k for k in free if last_chain[k] == chain(t.id)]
                m = same[0] if same else max(free, key=lambda k: (free_at[k], -k))
            free_at[m] = max(e, s)
            last_chain[m] = chain(t.id)
            out.append(TaskSchedule(task_id=t.id, machine_id=m, start_time=s * UNIT, end_time=e * UNIT))
    return out
