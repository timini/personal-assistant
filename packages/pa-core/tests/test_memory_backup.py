"""Tests for `pa-core memory backup`: off-repo snapshot and Drive copy."""

import json
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

import pa_core.memory as memory
import pa_core.memory_backup as mb


@pytest.fixture
def store():
    memory.add("fact", "shared list", "Shared list is a Google Sheet")
    memory.add("loop", "chase builder", "Chase builder quote", due="2026-01-08")


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    path = tmp_path / "cfg" / "memory-backup.json"
    monkeypatch.setenv("PA_MEMORY_BACKUP_CONFIG", str(path))
    return path


def run_cli(*argv):
    with patch("sys.argv", ["pa-core", "memory", "backup", *argv]):
        from pa_core.cli import main
        main()


def test_auto_memory_dir_derives_from_repo_path(monkeypatch):
    monkeypatch.delenv("PA_AUTO_MEMORY_DIR", raising=False)
    with patch("pa_core.config.PA_ROOT", Path("/Users/x/My Docs/PA")):
        assert mb.auto_memory_dir() == Path.home() / ".claude/projects/-Users-x-My-Docs-PA/memory"
    monkeypatch.setenv("PA_AUTO_MEMORY_DIR", "/tmp/elsewhere")
    assert mb.auto_memory_dir() == Path("/tmp/elsewhere")


def test_default_config_path_is_private(monkeypatch):
    monkeypatch.delenv("PA_MEMORY_BACKUP_CONFIG", raising=False)
    assert mb.config_path().parts[-2:] == ("private", "memory-backup.json")


def test_snapshot_written_and_indexed_once(tmp_path, store):
    folder = tmp_path / "auto"
    folder.mkdir()
    (folder / "MEMORY.md").write_text("- [Other](other.md) - existing")
    mb.write_snapshot(folder, now="2026-01-01 09:00")
    mb.write_snapshot(folder, now="2026-01-02 09:00")
    text = (folder / mb.SNAPSHOT_NAME).read_text()
    assert text.startswith("---\nname: pa-brief-snapshot")
    assert "taken 2026-01-02 09:00" in text
    assert "2026-01-08 chase-builder: Chase builder quote" in text
    index = (folder / "MEMORY.md").read_text()
    assert index.count(mb.SNAPSHOT_NAME) == 1
    assert index.startswith("- [Other](other.md) - existing\n- [PA brief snapshot]")
    assert not list(folder.glob(".snapshot-*"))


def test_empty_brief_keeps_last_snapshot(tmp_path):
    folder = tmp_path / "auto"
    folder.mkdir()
    (folder / mb.SNAPSHOT_NAME).write_text("good copy")
    with patch.object(memory, "render_brief", return_value=""):
        with pytest.raises(RuntimeError):
            mb.write_snapshot(folder)
    assert (folder / mb.SNAPSHOT_NAME).read_text() == "good copy"


def test_zip_store_contains_entries(tmp_path, store):
    path = mb.zip_store(tmp_path)
    assert path.name.startswith(mb.ZIP_PREFIX) and path.suffix == ".zip"
    names = zipfile.ZipFile(path).namelist()
    assert "memory/entries/shared-list.md" in names


def test_zip_store_refuses_empty_store(tmp_path):
    with pytest.raises(RuntimeError):
        mb.zip_store(tmp_path)


def test_ensure_folder_uses_cached_id(cfg):
    cfg.parent.mkdir()
    cfg.write_text(json.dumps({"drive_folder_id": "cached"}))
    with patch("pa_core.cli_runner.run_gws") as gws:
        assert mb.ensure_folder() == "cached"
    gws.assert_not_called()


def test_ensure_folder_finds_existing(cfg):
    with patch("pa_core.cli_runner.run_gws", return_value={"files": [{"id": "found"}]}) as gws:
        assert mb.ensure_folder() == "found"
    assert gws.call_count == 1
    assert json.loads(cfg.read_text())["drive_folder_id"] == "found"


def test_ensure_folder_creates_when_missing(cfg):
    with patch("pa_core.cli_runner.run_gws", side_effect=[{"files": []}, {"id": "new"}]) as gws:
        assert mb.ensure_folder() == "new"
    assert gws.call_args.kwargs["body"]["name"] == mb.DRIVE_FOLDER_NAME
    assert json.loads(cfg.read_text())["drive_folder_id"] == "new"


def test_upload_runs_gws_in_file_folder(tmp_path):
    f = tmp_path / "pa-memory-x.zip"
    f.write_text("z")
    with patch("pa_core.cli_runner.run_cli") as cli, \
            patch("pa_core.cli_runner.parse_json_output", return_value={"id": "f1"}):
        assert mb.upload(f, "folder")["id"] == "f1"
    cmd = cli.call_args.args[0]
    assert cmd[:4] == ["gws", "drive", "files", "create"]
    assert json.loads(cmd[cmd.index("--json") + 1]) == {"name": f.name, "parents": ["folder"]}
    assert cmd[cmd.index("--upload") + 1] == f.name
    assert cli.call_args.kwargs["cwd"] == tmp_path


def test_prune_trashes_beyond_keep():
    files = {"files": [{"id": f"id{i}", "name": f"pa-memory-{i}.zip"} for i in range(4)]}
    with patch("pa_core.cli_runner.run_gws", side_effect=[files, None, None]) as gws:
        assert mb.prune("folder", keep=2) == ["pa-memory-2.zip", "pa-memory-3.zip"]
    trash_calls = gws.call_args_list[1:]
    assert [c.args[3] for c in trash_calls] == [{"fileId": "id2"}, {"fileId": "id3"}]
    assert all(c.kwargs["body"] == {"trashed": True} for c in trash_calls)


def test_cli_backup_full_run(tmp_path, store, cfg, capsys):
    cfg.parent.mkdir()
    cfg.write_text(json.dumps({"drive_folder_id": "fold"}))
    with patch.object(mb, "upload", return_value={"id": "f1"}) as up, \
            patch.object(mb, "prune", return_value=["old.zip"]):
        run_cli("--snapshot-dir", str(tmp_path / "auto"), "--keep", "3")
    out = capsys.readouterr().out
    assert "Snapshot written" in out
    assert "drive/folders/fold" in out
    assert "Trashed old copies: old.zip" in out
    assert up.call_args.args[1] == "fold"


def test_cli_backup_no_drive(tmp_path, store, capsys):
    with patch.object(mb, "upload_backup") as up:
        run_cli("--no-drive", "--snapshot-dir", str(tmp_path / "auto"))
    up.assert_not_called()
    assert (tmp_path / "auto" / mb.SNAPSHOT_NAME).exists()


def test_cli_backup_failure_exits_nonzero(tmp_path, capsys):
    with pytest.raises(SystemExit):
        run_cli("--no-drive", "--snapshot-dir", str(tmp_path / "auto"))
    assert "Memory backup failed" in capsys.readouterr().err
