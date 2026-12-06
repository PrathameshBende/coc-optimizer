# optimizer/task_generator.py
import time
from typing import Any, Optional
from models import Task, NormalizedTaskMetadata, ResourceType

CATEGORIES = ["buildings", "units", "heroes", "spells", "siege_machines", "pets", "traps"]

INFRA_KEYS = {
    "Laboratory": "Lab", "Pet House": "PetHouse", "Hero Hall": "HeroHall",
    "Blacksmith": "Blacksmith", "Dark Spell Factory": "DSF", "Spell Factory": "SF",
    "Workshop": "Workshop", "Barracks": "Barracks", "Dark Barracks": "DarkBarracks",
    "Squad Barracks": "SquadBarracks",
}


def parse_export_state(export_data: dict, now: Optional[int] = None) -> dict[str, Any]:
    """Expand the export into per-instance records: state[cat][data_id] = [{lvl, remaining}].

    In-game timers are relative to the export's own `timestamp`, not to "now".
    A timer that has already run out means that instance has actually reached lvl+1.
    """
    now = int(now if now is not None else time.time())
    exported_at = int(export_data.get("timestamp") or now)
    elapsed = max(0, now - exported_at)

    state: dict[str, Any] = {k: {} for k in CATEGORIES}

    def process_list(key: str, items: list[dict]) -> None:
        for item in items:
            if not isinstance(item, dict) or "data" not in item:
                continue
            data_id = item["data"]
            lvl = item.get("lvl", 0)
            cnt = item.get("cnt", 1) or 1
            timer = item.get("timer", 0) or 0
            bucket = state[key].setdefault(data_id, [])
            for i in range(cnt):
                remaining = 0
                cur = lvl
                if timer > 0 and i == 0:
                    remaining = timer - elapsed
                    if remaining <= 0:
                        cur, remaining = lvl + 1, 0   # finished since the export
                bucket.append({"lvl": cur, "remaining": remaining})

    # Only home-village arrays: builder-base (`*2`) data isn't in the metadata anyway.
    process_list("buildings", export_data.get("buildings", []))
    process_list("units", export_data.get("units", []))
    process_list("heroes", export_data.get("heroes", []))
    process_list("spells", export_data.get("spells", []))
    process_list("siege_machines", export_data.get("siege_machines", []))
    process_list("pets", export_data.get("pets", []))
    process_list("traps", export_data.get("traps", []))

    for cat in state.values():
        for insts in cat.values():
            insts.sort(key=lambda x: x["lvl"])
    return state


def get_instances(state: dict[str, Any], data_id: int) -> list[dict]:
    for category in CATEGORIES:
        if data_id in state[category]:
            return [dict(x) for x in state[category][data_id]]
    return []


def get_infra_levels(state: dict[str, Any], metadata: list[NormalizedTaskMetadata]) -> dict[str, int]:
    infra = {"TH": 1, **{v: 1 for v in INFRA_KEYS.values()}}
    for task in metadata:
        if task.resource != ResourceType.BUILDER:
            continue
        key = "TH" if task.name == "Town Hall" else INFRA_KEYS.get(task.name)
        if key:
            insts = get_instances(state, int(task.data_id))
            if insts:
                infra[key] = max(i["lvl"] for i in insts)
    return infra


def get_max_possible_infra(state, metadata, current_infra) -> dict[str, int]:
    max_infra = current_infra.copy()
    for task in metadata:
        key = INFRA_KEYS.get(task.name)
        if not key:
            continue
        insts = get_instances(state, int(task.data_id))
        current_lvl = max((i["lvl"] for i in insts), default=0)
        max_lvl = current_lvl
        for level_meta in task.levels:
            if level_meta.level <= current_lvl:
                continue
            if level_meta.town_hall_required and level_meta.town_hall_required > current_infra["TH"]:
                break
            max_lvl = level_meta.level
        max_infra[key] = max_lvl
    return max_infra


BUILDERS_HUT_ID = 1000015
BOB_HUT_ID = 1000064   # B.O.B's Hut: the 6th home-village builder


def detect_builder_count(export_data: dict) -> int:
    """Builders = built Builder's Huts + B.O.B's Hut (if unlocked)."""
    huts = bob = 0
    for e in export_data.get("buildings", []):
        if not isinstance(e, dict) or e.get("lvl", 0) < 1:
            continue
        if e.get("data") == BUILDERS_HUT_ID:
            huts += e.get("cnt", 1) or 1
        elif e.get("data") == BOB_HUT_ID:
            bob = 1
    return huts + bob


def allowed_count(count_by_th: Optional[dict[int, int]], th: int) -> int:
    """How many of a building this Town Hall allows (largest TH entry <= th)."""
    if not count_by_th:
        return 1
    eligible = [lvl for lvl in count_by_th if lvl <= th]
    return count_by_th[max(eligible)] if eligible else 0


def generate_tasks(export_data: dict, metadata: list[NormalizedTaskMetadata], now: Optional[int] = None) -> list[Task]:
    state = parse_export_state(export_data, now)
    current_infra = get_infra_levels(state, metadata)
    max_infra = get_max_possible_infra(state, metadata, current_infra)
    th = current_infra["TH"]

    infra_items = [m for m in metadata if m.name in INFRA_KEYS]
    regular_items = [m for m in metadata if m.name not in INFRA_KEYS and m.name != "Town Hall"]

    all_tasks: list[Task] = []
    infra_task_map: dict[tuple[int, int], str] = {}
    infra_id_map = {INFRA_KEYS[m.name]: int(m.data_id) for m in infra_items}

    def emit_chain(item: NormalizedTaskMetadata, idx: int, inst: dict, level_ok, extra_deps) -> None:
        start_lvl = inst["lvl"]
        prev_task_id = None
        for level_meta in item.levels:
            if level_meta.level <= start_lvl:
                continue
            if not level_ok(level_meta):
                break
            task_id = f"{item.data_id}_{level_meta.level}_{idx}"
            in_progress = inst["remaining"] > 0 and level_meta.level == start_lvl + 1
            if in_progress:
                task = Task(id=task_id, duration=inst["remaining"], deps=[], resource=item.resource,
                            locked=True, source="game", full_duration=level_meta.duration_seconds)
            else:
                deps = [prev_task_id] if prev_task_id else []
                deps += [d for d in extra_deps(level_meta) if d and d not in deps]
                task = Task(id=task_id, duration=level_meta.duration_seconds, deps=deps,
                            resource=item.resource, full_duration=level_meta.duration_seconds)
            all_tasks.append(task)
            if item.name in INFRA_KEYS:
                infra_task_map[(int(item.data_id), level_meta.level)] = task_id
            prev_task_id = task_id

    th_ok = lambda lm: not (lm.town_hall_required and lm.town_hall_required > th)

    # --- PASS 1: infrastructure (Lab, Pet House, Hero Hall, ...) ---
    for item in infra_items:
        insts = get_instances(state, int(item.data_id)) or [{"lvl": 0, "remaining": 0}]
        for idx, inst in enumerate(insts):
            emit_chain(item, idx, inst, th_ok, lambda lm: [])

    def infra_dep(key: str, required: Optional[int]) -> Optional[str]:
        if required and required > current_infra[key]:
            return infra_task_map.get((infra_id_map.get(key, 0), required))
        return None

    ceilings = [
        ("hero_hall_required", "HeroHall"), ("lab_required", "Lab"),
        ("pet_house_required", "PetHouse"), ("dark_spell_factory_required", "DSF"),
        ("spell_factory_required", "SF"), ("workshop_required", "Workshop"),
        ("barracks_required", "Barracks"), ("dark_barracks_required", "DarkBarracks"),
        ("squad_barracks_required", "SquadBarracks"),
    ]

    def regular_ok(lm) -> bool:
        if not th_ok(lm):
            return False
        return all(not getattr(lm, attr) or getattr(lm, attr) <= max_infra[key] for attr, key in ceilings)

    def regular_deps(lm) -> list:
        return [infra_dep(key, getattr(lm, attr)) for attr, key in ceilings]

    # --- PASS 2: everything else ---
    for item in regular_items:
        insts = get_instances(state, int(item.data_id))
        if item.resource == ResourceType.BUILDER:
            want = allowed_count(item.count_by_th, th)
        else:
            want = 1
        while len(insts) < want:
            insts.append({"lvl": 0, "remaining": 0})
        for idx, inst in enumerate(insts):
            emit_chain(item, idx, inst, regular_ok, regular_deps)

    # --- PASS 3: in-progress upgrades on things the game data doesn't know yet ---
    # We can't plan their future levels, but the builder/lab is busy until they end.
    known = {int(m.data_id) for m in metadata}
    pool_of = {"buildings": ResourceType.BUILDER, "heroes": ResourceType.BUILDER,
               "traps": ResourceType.BUILDER, "units": ResourceType.LAB,
               "spells": ResourceType.LAB, "siege_machines": ResourceType.LAB,
               "pets": ResourceType.PET}
    for cat, pool in pool_of.items():
        for data_id, insts in state[cat].items():
            if data_id in known:
                continue
            for idx, inst in enumerate(insts):
                if inst["remaining"] > 0:
                    all_tasks.append(Task(id=f"{data_id}_{inst['lvl'] + 1}_{idx}", duration=inst["remaining"],
                                          deps=[], resource=pool, locked=True, source="game",
                                          full_duration=inst["remaining"]))

    return all_tasks
