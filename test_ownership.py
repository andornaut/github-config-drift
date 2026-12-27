"""Unit tests for drift/ownership.py."""

import json
import subprocess
from pathlib import Path

import pytest

from drift import github, inventory, ownership
from test_support import StubResult, cd, raising, run_returning


class TestRootOwned:
    def test_a_root_owned_directory_stands_for_its_contents(self):
        assert ownership.root_owned(Path("/etc")) == ["/etc"]

    def test_files_of_another_owner_and_links_to_root_owned_ones_are_not_reported(self, tmp_path):
        (tmp_path / "file").touch()
        (tmp_path / "link").symlink_to("/etc")
        assert ownership.root_owned(tmp_path) == []

    def test_a_scan_that_cannot_finish_is_not_a_clean_one(self, tmp_path):
        with pytest.raises(github.GhError, match="missing"):
            ownership.root_owned(tmp_path / "missing")

    def test_a_missing_find_is_not_a_clean_scan(self, monkeypatch, tmp_path):
        monkeypatch.setattr(subprocess, "run", raising(FileNotFoundError("find")))
        with pytest.raises(github.GhError, match="find"):
            ownership.root_owned(tmp_path)


def test_each_checkout_with_root_owned_paths_is_one_finding(monkeypatch):
    monkeypatch.setattr(
        subprocess, "run", run_returning(StubResult(stdout=""), StubResult(stdout="/src/b/x\n/src/b/y\n"))
    )
    assert ownership.ownership_findings([Path("/src/b"), Path("/src/a")]) == [
        ("/src/b: root-owned files", "/src/b/x\n/src/b/y")
    ]


class TestSweep:
    @pytest.fixture(autouse=True)
    def _checkouts(self, monkeypatch):
        checkouts = {
            "andornaut/gog": [Path("/src/gog"), Path("/src/gog-worktree")],
            "andornaut/archived": [Path("/src/archived")],
            "andornaut/excluded": [Path("/src/excluded")],
        }
        monkeypatch.setattr(inventory, "source_checkouts", lambda source_dir: checkouts)

        def gh(command, endpoint):
            name = endpoint.removeprefix("repos/")
            return json.dumps({"full_name": name, "archived": name.endswith("archived"), "fork": False})

        monkeypatch.setattr(github, "gh", gh)
        monkeypatch.setattr(cd, "check", lambda repo, uses=None, unread=None: [])

    def test_the_local_sweep_scans_every_checkout_that_is_not_excluded(self, monkeypatch, capsys):
        scanned = []

        def root_owned(directory):
            scanned.append(directory)
            return [f"{directory}/node_modules"] if directory.name == "archived" else []

        monkeypatch.setattr(ownership, "root_owned", root_owned)
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--exclude", "excluded"])
        assert cd.main() == 1
        assert scanned == [Path("/src/archived"), Path("/src/gog"), Path("/src/gog-worktree")]
        assert "===== /src/archived: root-owned files\n/src/archived/node_modules\n" in capsys.readouterr().out

    def test_a_failed_scan_leaves_the_sweep_incomplete(self, monkeypatch, capsys):
        monkeypatch.setattr(ownership, "root_owned", raising(github.GhError("cannot scan /src/gog")))
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py"])
        assert cd.main() == 2
        assert capsys.readouterr().out == ""

    @pytest.mark.parametrize("arguments", [["--repo", "gog"], ["--all-remote"], ["--list-repos"]])
    def test_a_run_that_reads_only_github_or_lists_names_does_not_scan(self, monkeypatch, arguments):
        monkeypatch.setattr(ownership, "root_owned", raising(AssertionError("the checkouts must not be scanned")))
        monkeypatch.setattr(inventory, "repositories", lambda: ["andornaut/gog"])
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", *arguments])
        assert cd.main() == 0
