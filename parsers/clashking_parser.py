# optimizer/parsers/clashking_parser.py
"""Parse ClashKingAssets static data into NormalizedTaskMetadata.

Level conventions in ClashKing's data (taken from the game's own files):
* buildings / traps: `build_time` on level N = time to build/upgrade TO level N.
* heroes / troops / spells / pets / guardians: `upgrade_time` on level N = time to
  upgrade FROM N to N+1. We shift it so NormalizedLevel(N).duration is always
  "time to reach N", like everywhere else in the optimizer.
* Requirements (`required_townhall`, `required_lab_level`, ...) on level N are the
  requirements for *having* level N — no shift.
"""
import json
from pathlib import Path
from typing import Optional
from models import NormalizedTaskMetadata, NormalizedLevel, ResourceType

# Troop/spell unlock building -> NormalizedLevel field (applies to every level).
PRODUCTION_REQ = {
    "Barracks": "barracks_required",
    "Dark Barracks": "dark_barracks_required",
    "Squad Barracks": "squad_barracks_required",
    "Workshop": "workshop_required",
    "Spell Factory": "spell_factory_required",
    "Dark Spell Factory": "dark_spell_factory_required",
}


def _items(path: Path) -> list[dict]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8"))
    return data.get("items", []) if isinstance(data, dict) else data


def _home(item: dict) -> bool:
    return item.get("village", "home") == "home"


def _dur(v) -> Optional[int]:
    return int(v) if isinstance(v, (int, float)) and v > 0 else None


def count_by_th(buildings: list[dict]) -> dict[int, dict[int, int]]:
    """{data_id: {th_level: count}} from the Town Hall's per-level `unlocks` lists."""
    th = next((b for b in buildings if b.get("type") == "Town Hall" and _home(b)), None)
    if not th:
        return {}
    running: dict[int, int] = {}
    out: dict[int, dict[int, int]] = {}
    for lvl in sorted(th["levels"], key=lambda l: l["level"]):
        for u in lvl.get("unlocks") or []:
            running[u["_id"]] = running.get(u["_id"], 0) + int(u.get("quantity", 0))
        for did, cnt in running.items():
            out.setdefault(did, {})[lvl["level"]] = cnt
    return out


def _structure(item: dict, counts: dict) -> Optional[NormalizedTaskMetadata]:
    """Buildings and traps (builder). Supercharge levels are kept out (separate list)."""
    levels = []
    for l in sorted(item.get("levels", []), key=lambda l: l["level"]):
        d = _dur(l.get("build_time"))
        if d is None:
            continue
        levels.append(NormalizedLevel(level=l["level"], duration_seconds=d,
                                      town_hall_required=l.get("required_townhall")))
    if not levels:
        return None
    return NormalizedTaskMetadata(data_id=str(item["_id"]), name=item["name"], resource=ResourceType.BUILDER,
                                  count_by_th=counts.get(item["_id"]), levels=levels)


def _upgradable(item: dict, resource: ResourceType, extra) -> Optional[NormalizedTaskMetadata]:
    """Heroes, troops, spells, pets, guardians: shift upgrade_time by one level."""
    raw = sorted(item.get("levels", []), key=lambda l: l["level"])
    by_level = {l["level"]: l for l in raw}
    levels = []
    for l in raw:
        prev = by_level.get(l["level"] - 1)
        d = _dur(prev.get("upgrade_time")) if prev else None
        if d is None:
            continue  # level 1 (unlock) or an instant level
        levels.append(NormalizedLevel(level=l["level"], duration_seconds=d,
                                      town_hall_required=l.get("required_townhall"), **extra(item, l)))
    if not levels:
        return None
    return NormalizedTaskMetadata(data_id=str(item["_id"]), name=item["name"], resource=resource, levels=levels)


def parse_clashking_metadata(base_dir: Path) -> list[NormalizedTaskMetadata]:
    base_dir = Path(base_dir)
    buildings = [b for b in _items(base_dir / "buildings.json") if _home(b)]
    traps = [t for t in _items(base_dir / "traps.json") if _home(t)]
    counts = count_by_th(buildings)
    out: list[NormalizedTaskMetadata] = []

    for item in buildings + traps:
        if item.get("type") == "Wall":
            continue  # walls are bought, not built over time
        m = _structure(item, counts)
        if m:
            out.append(m)

    def hero_req(_item, l):
        return {"hero_hall_required": l.get("required_hero_tavern_level")}

    def lab_req(item, l):
        req = {"lab_required": l.get("required_lab_level")}
        field = PRODUCTION_REQ.get(item.get("production_building"))
        if field and item.get("production_building_level"):
            req[field] = item["production_building_level"]
        return req

    def pet_req(_item, l):
        return {"pet_house_required": l.get("required_pet_house_level")}

    for item in _items(base_dir / "heroes.json"):
        if _home(item):
            m = _upgradable(item, ResourceType.BUILDER, hero_req)
            if m:
                out.append(m)

    for fname in ("troops.json", "spells.json"):
        for item in _items(base_dir / fname):
            # Super troops are boosted, seasonal troops are temporary: neither is researched.
            if not _home(item) or item.get("super_troop") or item.get("is_seasonal"):
                continue
            m = _upgradable(item, ResourceType.LAB, lab_req)
            if m:
                out.append(m)

    for item in _items(base_dir / "pets.json"):
        m = _upgradable(item, ResourceType.PET, pet_req)
        if m:
            out.append(m)

    for item in _items(base_dir / "guardians.json"):
        m = _upgradable(item, ResourceType.BUILDER, lambda i, l: {})
        if m:
            out.append(m)

    return out
