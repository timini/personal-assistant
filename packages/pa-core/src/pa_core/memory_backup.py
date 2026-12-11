"""Keep copies of the memory store outside the repository.

Two copies, for when the repo cannot be read (for example a macOS privacy block on
~/Documents):

- a Markdown snapshot of the brief and every open loop, written to the Claude Code
  auto-memory directory for this repo, which Claude loads from outside the repo;
- a zip of the memory store uploaded to a private Google Drive folder, keeping the
  newest copies and trashing older ones.
"""

import datetime
import json
import os
import re
import tempfile
import zipfile
from pathlib import Path

from pa_core import memory

SNAPSHOT_NAME = "pa-brief-snapshot.md"
DRIVE_FOLDER_NAME = "PA memory backup"
ZIP_PREFIX = "pa-memory-"
KEEP = 14


def auto_memory_dir() -> Path:
    """Claude Code's per-project memory folder for this repo ($PA_AUTO_MEMORY_DIR overrides)."""
    env = os.environ.get("PA_AUTO_MEMORY_DIR")
    if env:
        return Path(env).expanduser()
    from pa_core.config import PA_ROOT
    return Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(PA_ROOT)) / "memory"


def config_path() -> Path:
    """Ignored file holding the Drive folder id ($PA_MEMORY_BACKUP_CONFIG overrides)."""
    env = os.environ.get("PA_MEMORY_BACKUP_CONFIG")
    if env:
        return Path(env).expanduser()
    from pa_core.config import PA_ROOT
    return PA_ROOT / "private" / "memory-backup.json"


# ---------------------------------------------------------------------------
# Local snapshot
# ---------------------------------------------------------------------------

def render_snapshot(now: str | None = None) -> str:
    """The brief plus every open loop with its due date, under Claude memory frontmatter."""
    now = now or datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    brief = memory.render_brief()
    if not brief.strip():
        raise RuntimeError("Memory brief is empty; refusing to overwrite the snapshot")
    loops = sorted(memory.list_entries("loop"), key=lambda e: str(e.get("due", "")))
    loop_lines = [f"- {e.get('due') or 'no date'} {e['name']}: {e.get('summary', '')}" for e in loops]
    return "\n".join([
        "---",
        "name: pa-brief-snapshot",
        f"description: Copy of the PA memory brief and open loops taken {now}; use only if the PA repo is unreadable",
        "metadata:",
        "  type: reference",
        "---",
        "",
        f"Snapshot of `pa-core memory brief` taken {now}. It may be out of date: the live store in the repo wins.",
        "",
        brief.rstrip(),
        "",
        "### All open loops (by due date)",
        *(loop_lines or ["- none"]),
        "",
    ])


def _ensure_indexed(folder: Path, filename: str, line: str) -> None:
    index = folder / "MEMORY.md"
    text = index.read_text() if index.exists() else ""
    if f"({filename})" in text:
        return
    with index.open("a") as f:
        if text and not text.endswith("\n"):
            f.write("\n")
        f.write(line + "\n")


def write_snapshot(folder: Path | None = None, now: str | None = None) -> Path:
    """Write the snapshot atomically, so a failed run never replaces the last good copy."""
    folder = folder or auto_memory_dir()
    folder.mkdir(parents=True, exist_ok=True)
    text = render_snapshot(now)
    target = folder / SNAPSHOT_NAME
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".snapshot-", suffix=".md")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, target)
    _ensure_indexed(folder, SNAPSHOT_NAME,
                    f"- [PA brief snapshot]({SNAPSHOT_NAME}) - dated copy of the memory brief and open loops; "
                    "use if the PA repo is unreadable")
    return target


# ---------------------------------------------------------------------------
# Drive copy
# ---------------------------------------------------------------------------

def zip_store(dest_dir: Path, now: datetime.datetime | None = None) -> Path:
    """Zip the memory store into dest_dir. Refuses an empty or missing store."""
    src = memory.memory_dir()
    files = [p for p in sorted(src.rglob("*")) if p.is_file()] if src.exists() else []
    if not any(p.parent.name == "entries" for p in files):
        raise RuntimeError(f"No memory entries found in {src}; refusing to upload an empty backup")
    stamp = (now or datetime.datetime.now()).strftime("%Y-%m-%d-%H%M")
    path = dest_dir / f"{ZIP_PREFIX}{stamp}.zip"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in files:
            zf.write(p, Path("memory") / p.relative_to(src))
    return path


def ensure_folder() -> str:
    """Find or create the private Drive folder; cache its id in the ignored config file."""
    from pa_core.cli_runner import run_gws

    cfg_file = config_path()
    cfg = json.loads(cfg_file.read_text()) if cfg_file.exists() else {}
    if cfg.get("drive_folder_id"):
        return cfg["drive_folder_id"]
    query = (f"name='{DRIVE_FOLDER_NAME}' and mimeType='application/vnd.google-apps.folder' "
             "and 'me' in owners and trashed=false")
    found = (run_gws("drive", "files", "list", {"q": query, "fields": "files(id,name)"}) or {}).get("files", [])
    if found:
        folder_id = found[0]["id"]
    else:
        folder_id = run_gws("drive", "files", "create", body={
            "name": DRIVE_FOLDER_NAME, "mimeType": "application/vnd.google-apps.folder"})["id"]
    cfg["drive_folder_id"] = folder_id
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(json.dumps(cfg, indent=2) + "\n")
    return folder_id


def upload(path: Path, folder_id: str) -> dict:
    from pa_core.cli_runner import parse_json_output, run_cli

    result = run_cli(["gws", "drive", "files", "create",
                      "--json", json.dumps({"name": path.name, "parents": [folder_id]}),
                      "--upload", path.name], cwd=path.parent, timeout=120)
    return parse_json_output(result)


def prune(folder_id: str, keep: int = KEEP) -> list[str]:
    """Trash all but the newest `keep` backups in the folder."""
    from pa_core.cli_runner import run_gws

    query = f"'{folder_id}' in parents and name contains '{ZIP_PREFIX}' and trashed=false"
    files = (run_gws("drive", "files", "list", {
        "q": query, "fields": "files(id,name,createdTime)", "orderBy": "createdTime desc", "pageSize": 100,
    }) or {}).get("files", [])
    trashed = []
    for f in files[keep:]:
        run_gws("drive", "files", "update", {"fileId": f["id"]}, body={"trashed": True})
        trashed.append(f["name"])
    return trashed


def upload_backup(keep: int = KEEP) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        path = zip_store(Path(tmp))
        folder_id = ensure_folder()
        created = upload(path, folder_id)
        trashed = prune(folder_id, keep)
    return {"name": path.name, "id": created.get("id"), "folder_id": folder_id, "trashed": trashed}


def run(snapshot_dir: Path | None = None, drive: bool = True, keep: int = KEEP) -> list[str]:
    """Write the snapshot and, unless drive is False, upload a zip. Returns report lines."""
    lines = [f"Snapshot written: {write_snapshot(snapshot_dir)}"]
    if drive:
        result = upload_backup(keep)
        lines.append(f"Uploaded {result['name']} to Drive folder "
                     f"https://drive.google.com/drive/folders/{result['folder_id']}")
        if result["trashed"]:
            lines.append(f"Trashed old copies: {', '.join(result['trashed'])}")
    return lines
