# optimizer/run_pipeline.py
import json
import sys
import time
from pathlib import Path
from collections import defaultdict
from parsers import parse_all_metadata
from task_generator import generate_tasks, detect_builder_count
from exact_scheduler import solve_exact
from models import ResourceType, Task
from config import config
from logging_utils import pipeline_logger
from validation import data_validator, file_validator
from cache import metadata_cache
from update_data import ensure_data, read_meta

MACHINE_COUNTS = {
    ResourceType.BUILDER: config.config.machine.builder_count,
    ResourceType.LAB: config.config.machine.lab_count,
    ResourceType.PET: config.config.machine.pet_count,
}


def load_running(state_path: Path) -> dict:
    """Read in-progress upgrades tracked by the widget (state.json v2)."""
    if not state_path.exists():
        return {}
    try:
        data = json.loads(state_path.read_text())
    except Exception as e:
        pipeline_logger.logger.warning(f"Could not read widget state {state_path}: {e}")
        return {}
    if not isinstance(data, dict) or data.get("version") != 2:
        return {}
    return data.get("running") or {}


def apply_running(tasks: list[Task], running: dict, now: int):
    """Lock widget-tracked upgrades onto the builder they're really running on.

    Returns (tasks, blockers). A running entry that no longer matches any task
    still keeps its machine busy (blocker) until it ends.
    """
    by_id = {t.id: t for t in tasks}
    by_key = defaultdict(list)  # (dataId, level) -> tasks
    for t in tasks:
        p = t.id.split("_")
        by_key[(p[0], p[1])].append(t)

    blockers = []
    claimed = set()
    for res_name, entry in running.items():
        try:
            pool_name, idx = res_name.rsplit(" ", 1)
            pool, machine = ResourceType(pool_name), int(idx)
            started, full = int(entry["started_at"]), int(entry["duration_s"])
        except (ValueError, KeyError, TypeError):
            continue
        remaining = max(0, started + full - now)
        tid = entry.get("task_id", "")
        task = by_id.get(tid)
        if task is None or task.id in claimed:
            p = tid.split("_")
            cands = [t for t in by_key.get((p[0], p[1] if len(p) > 1 else ""), []) if t.id not in claimed]
            task = cands[0] if cands else None
        if task is None or task.resource != pool:
            if remaining > 0:
                blockers.append((pool, machine, remaining))
            continue
        claimed.add(task.id)
        task.locked, task.machine, task.source = True, machine, "widget"
        task.duration, task.deps, task.release_time = remaining, [], 0
        task.full_duration = full
    return tasks, blockers


def resolve_data_dir(local_dir: str) -> tuple[Path, str]:
    """Pick the game data: auto-updated ClashKingAssets, else the local clash-of-clans-data copy."""
    paths = config.config.paths
    if paths.data_source == "clashking":
        ck = Path(paths.clashking_dir)
        if ensure_data(ck, paths.data_max_age_days, log=pipeline_logger.logger.info):
            meta = read_meta(ck)
            return ck, f"ClashKingAssets {meta.get('commit', '')} {meta.get('commit_date', '')[:10]}".strip()
        pipeline_logger.logger.warning("ClashKingAssets data unavailable — falling back to local data dir")
    local = Path(local_dir)
    if not local.exists():
        local = Path(__file__).parent / local_dir
    if not local.exists():
        raise FileNotFoundError(f"Data directory not found: {local_dir}")
    return local, f"local: {local}"


def run_pipeline(export_path: str, data_dir: str, output_path: str = None):
    now = int(time.time())  # every offset in schedule.json is relative to this
    output_path = output_path or config.config.paths.schedule_file
    try:
        export_path_obj = Path(export_path)
        if not export_path_obj.exists():
            raise FileNotFoundError(f"Village export file not found: {export_path_obj}")
        data_dir_path, data_label = resolve_data_dir(data_dir)
        pipeline_logger.log_pipeline_start(export_path, str(data_dir_path))
        pipeline_logger.logger.info(f"Game data: {data_label}")

        metadata = metadata_cache.get_metadata(str(data_dir_path))
        if metadata is None:
            metadata = parse_all_metadata(data_dir_path)
            metadata_cache.set_metadata(str(data_dir_path), metadata)
        pipeline_logger.log_metadata_loaded(len(metadata))

        export_data = file_validator.validate_json_file(export_path, "Village export")
        if export_data is None:
            raise ValueError("Invalid village export format")
        validation_result = data_validator.validate_village_export(export_data)
        if not validation_result.is_valid:
            raise ValueError(f"Invalid village export: {validation_result.errors}")

        export_age_days = (now - int(export_data.get("timestamp") or now)) / 86400
        if export_age_days > 14:
            pipeline_logger.logger.warning(
                f"Village export is {export_age_days:.0f} days old — re-export for accurate levels/timers.")

        detected = detect_builder_count(export_data)
        if detected > MACHINE_COUNTS[ResourceType.BUILDER]:
            pipeline_logger.logger.info(f"Village has {detected} builders (B.O.B's Hut counted)")
            MACHINE_COUNTS[ResourceType.BUILDER] = detected

        # Task generation depends on the clock (in-game timers), so it isn't cached.
        all_tasks = generate_tasks(export_data, metadata, now=now)

        completed_ids = set()
        completed_tasks_path = Path(config.config.paths.completed_tasks_file)
        if completed_tasks_path.exists():
            try:
                data = json.loads(completed_tasks_path.read_text())
                if isinstance(data, list):
                    completed_ids = set(data)
            except Exception as e:
                pipeline_logger.logger.warning(f"Could not load completed tasks: {e}")
        all_tasks = [t for t in all_tasks if t.id not in completed_ids]
        known = {t.id for t in all_tasks}
        for t in all_tasks:
            t.deps = [d for d in t.deps if d in known]

        running = load_running(Path(config.config.paths.state_file))
        all_tasks, blockers = apply_running(all_tasks, running, now)
        n_locked = sum(1 for t in all_tasks if t.locked)
        pipeline_logger.log_tasks_generated(len(all_tasks))
        pipeline_logger.logger.info(f"{n_locked} upgrades already in progress, {len(blockers)} busy-only builders")

        pipeline_logger.log_solver_start(config.config.solver.time_limit_seconds)
        t0 = time.time()
        final_schedules = solve_exact(
            MACHINE_COUNTS, all_tasks,
            time_limit_seconds=config.config.solver.time_limit_seconds,
            target_gap=config.config.solver.target_gap_percentage,
            blockers=blockers,
        )
        solve_seconds = time.time() - t0
        makespan_seconds = max((s.end_time for s in final_schedules), default=0)
        pipeline_logger.log_solver_complete(len(final_schedules), makespan_seconds / 86400)

        task_by_id = {t.id: t for t in all_tasks}
        name_map = {str(m.data_id): m.name for m in metadata}
        machine_tasks = defaultdict(list)
        pool_finish = defaultdict(int)
        for s in final_schedules:
            task = task_by_id[s.task_id]
            machine_tasks[f"{task.resource.value} {s.machine_id}"].append(s)
            pool_finish[task.resource.value] = max(pool_finish[task.resource.value], s.end_time)

        schedule_data = {
            "version": 2,
            "generated_at": now,
            "makespan_hours": makespan_seconds / 3600,
            "makespan_days": makespan_seconds / 86400,
            "pool_finish_days": {k: v / 86400 for k, v in pool_finish.items()},
            "solve_seconds": round(solve_seconds, 1),
            "export_timestamp": export_data.get("timestamp"),
            "data_source": data_label,
            "resources": {},
        }
        for m_id, tasks in sorted(machine_tasks.items()):
            rows = []
            for ts in sorted(tasks, key=lambda x: (x.start_time, x.end_time)):
                task = task_by_id[ts.task_id]
                parts = ts.task_id.split("_")
                full = task.full_duration or task.duration
                rows.append({
                    "task_id": ts.task_id,
                    "name": name_map.get(parts[0], f"Unknown ({parts[0]})"),
                    "level": int(parts[1]),
                    "start_s": ts.start_time,          # seconds after generated_at
                    "end_s": ts.end_time,
                    "start_hour": ts.start_time / 3600,
                    "end_hour": ts.end_time / 3600,
                    "duration_hours": full / 3600,     # full level duration
                    "duration_s": full,
                    "locked": task.locked,
                    "source": task.source,
                    "deps": task.deps,
                })
            schedule_data["resources"][m_id] = rows

        output_path_obj = Path(output_path)
        output_path_obj.parent.mkdir(parents=True, exist_ok=True)
        tmp = output_path_obj.with_suffix(output_path_obj.suffix + ".tmp")
        tmp.write_text(json.dumps(schedule_data, indent=2))
        tmp.replace(output_path_obj)  # atomic: the widget never reads a half-written file
        pipeline_logger.log_pipeline_complete(str(output_path))

        validation_result = data_validator.validate_schedule(schedule_data)
        if validation_result.errors:
            raise ValueError(f"Schedule validation errors: {validation_result.errors}")
        return schedule_data
    except Exception as e:
        pipeline_logger.log_error("pipeline", e)
        raise


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python run_pipeline.py <path_to_export.json> [path_to_data_dir]")
        sys.exit(1)
    export_path = sys.argv[1]
    data_dir = sys.argv[2] if len(sys.argv) > 2 else config.config.paths.data_dir
    print(f"Export: {export_path}\nData dir: {data_dir}\nOutput: {config.config.paths.schedule_file}")
    try:
        result = run_pipeline(export_path, data_dir)
        pf = result["pool_finish_days"]
        print("Pipeline completed successfully!")
        print("  Finish: " + ", ".join(f"{k} {v:.1f}d" for k, v in sorted(pf.items())))
    except Exception as e:
        print(f"Pipeline failed: {e}")
        sys.exit(1)
