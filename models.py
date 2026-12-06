# optimizer/models.py
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

class ResourceType(Enum):
    BUILDER = "BUILDER"
    LAB = "LAB"
    PET = "PET"

@dataclass
class Task:
    id: str
    duration: int                      # seconds still needed (remaining, for locked tasks)
    deps: list[str]
    resource: ResourceType
    release_time: int = 0              # earliest start, seconds from "now"
    locked: bool = False               # already in progress: must start at t=0
    machine: Optional[int] = None      # 1-based machine index a locked task is pinned to
    source: Optional[str] = None       # "widget" | "game" for locked tasks
    full_duration: Optional[int] = None  # full level duration in seconds (for progress display)

@dataclass
class TaskSchedule:
    task_id: str
    machine_id: int
    start_time: int   # seconds from "now"
    end_time: int     # seconds from "now"

@dataclass
class NormalizedLevel:
    level: int
    duration_seconds: int
    town_hall_required: Optional[int] = None
    hero_hall_required: Optional[int] = None
    lab_required: Optional[int] = None
    pet_house_required: Optional[int] = None
    spell_factory_required: Optional[int] = None
    dark_spell_factory_required: Optional[int] = None
    workshop_required: Optional[int] = None
    barracks_required: Optional[int] = None
    dark_barracks_required: Optional[int] = None
    squad_barracks_required: Optional[int] = None
    supercharge: bool = False

@dataclass
class NormalizedTaskMetadata:
    data_id: str
    name: str
    resource: ResourceType
    count_by_th: Optional[dict[int, int]] = None
    levels: list[NormalizedLevel] = field(default_factory=list)
