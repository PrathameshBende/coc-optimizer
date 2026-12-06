"""Download Clash of Clans game data from ClashKingAssets.

ClashKingAssets (https://github.com/ClashKingInc/ClashKingAssets) extracts its
static data straight from Supercell's game files and is updated with each game
update. Its item ids are the same ids used by the in-game village export.

Usage:  python3 update_data.py [--force]
The pipeline also calls ensure_data() and refreshes automatically when the local
copy is older than `max_age_days` (failures there are non-fatal).
"""
import json
import sys
import time
import urllib.request
from pathlib import Path

REPO = "ClashKingInc/ClashKingAssets"
BRANCH = "main"
RAW = f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/assets/static_data/{{name}}.json"
COMMIT_API = f"https://api.github.com/repos/{REPO}/commits?path=assets/static_data&per_page=1&sha={BRANCH}"
FILES = ["buildings", "traps", "guardians", "heroes", "troops", "spells", "pets"]
DEFAULT_DIR = Path(__file__).parent / "data" / "clashking"
META = "_meta.json"
UA = {"User-Agent": "coc-tracker-data-updater"}


def _get(url: str, timeout: float) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read()


def read_meta(data_dir: Path = DEFAULT_DIR) -> dict:
    try:
        return json.loads((Path(data_dir) / META).read_text())
    except Exception:
        return {}


def have_data(data_dir: Path = DEFAULT_DIR) -> bool:
    return all((Path(data_dir) / f"{n}.json").exists() for n in FILES)


def download(data_dir: Path = DEFAULT_DIR, timeout: float = 20) -> dict:
    """Fetch every file first, then swap them in, so a failed download never
    leaves a half-updated mix behind."""
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    blobs = {}
    for name in FILES:
        raw = _get(RAW.format(name=name), timeout)
        parsed = json.loads(raw)
        if not isinstance(parsed, dict) or not isinstance(parsed.get("items"), list) or not parsed["items"]:
            raise ValueError(f"{name}.json has an unexpected format")
        blobs[name] = raw
    meta = {"source": f"https://github.com/{REPO}", "fetched_at": int(time.time())}
    try:
        commit = json.loads(_get(COMMIT_API, timeout))[0]
        meta["commit"] = commit["sha"][:7]
        meta["commit_date"] = commit["commit"]["committer"]["date"]
    except Exception:
        pass  # commit info is informational only (API is rate-limited)
    for name, raw in blobs.items():
        tmp = data_dir / f"{name}.json.tmp"
        tmp.write_bytes(raw)
        tmp.replace(data_dir / f"{name}.json")
    (data_dir / META).write_text(json.dumps(meta, indent=2))
    return meta


def ensure_data(data_dir: Path = DEFAULT_DIR, max_age_days: float = 3, log=print) -> bool:
    """Make sure local data exists; refresh it if stale. Returns True if usable data is present."""
    data_dir = Path(data_dir)
    age_days = (time.time() - read_meta(data_dir).get("fetched_at", 0)) / 86400
    if have_data(data_dir) and age_days < max_age_days:
        return True
    try:
        meta = download(data_dir)
        log(f"Game data updated from ClashKingAssets ({meta.get('commit', '?')}, {meta.get('commit_date', '')[:10]})")
    except Exception as e:
        if have_data(data_dir):
            log(f"Could not refresh game data ({e}); using copy from {age_days:.0f} days ago")
        else:
            log(f"Could not download game data: {e}")
    return have_data(data_dir)


if __name__ == "__main__":
    target = DEFAULT_DIR
    if "--force" in sys.argv or not have_data(target):
        m = download(target)
        print(f"Downloaded {len(FILES)} files to {target} (ClashKingAssets {m.get('commit', '?')}, {m.get('commit_date', '')[:10]})")
    else:
        ensure_data(target, max_age_days=0)
