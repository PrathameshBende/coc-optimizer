# optimizer/parsers/__init__.py
from pathlib import Path
from models import NormalizedTaskMetadata
from parsers.builder_parser import parse_builder_metadata
from parsers.lab_parser import parse_lab_metadata
from parsers.pet_parser import parse_pet_metadata
from parsers.clashking_parser import parse_clashking_metadata

def parse_all_metadata(base_data_dir: Path) -> list[NormalizedTaskMetadata]:
    """Returns all normalized metadata from either data layout:
    ClashKingAssets (flat buildings.json, troops.json, ...) or
    clash-of-clans-data (one JSON file per item in category folders)."""
    base_data_dir = Path(base_data_dir)
    if (base_data_dir / "buildings.json").exists():
        return parse_clashking_metadata(base_data_dir)
    metadata = []
    metadata.extend(parse_builder_metadata(base_data_dir))
    metadata.extend(parse_lab_metadata(base_data_dir))
    metadata.extend(parse_pet_metadata(base_data_dir))
    return metadata