"""Unit tests for drift/inventory.py."""

import json
import subprocess

from drift import github, inventory
from test_support import cd, raising


def source_git(directory, *args):
    subprocess.run(  # noqa: S603 Git commands operate only on test fixtures.
        ["/usr/bin/git", "-C", str(directory), *args],
        check=True,
        capture_output=True,
    )


def source_checkout(directory, origin=None):
    directory.mkdir(parents=True)
    source_git(directory, "init", "--quiet")
    if origin is not None:
        source_git(directory, "remote", "add", "origin", origin)


class TestSourceScope:
    def test_default_lists_active_owned_checkouts_and_linked_worktrees(self, monkeypatch, tmp_path, capsys):
        source = tmp_path / "src"
        source_checkout(source / "deep" / "renamed", "git@github.com:Andornaut/PROJECT.git")
        source_checkout(source / "duplicate", "https://github.com/andornaut/project")
        source_checkout(source / "archived", "https://github.com/andornaut/archived.git")
        source_checkout(source / "other", "https://github.com/BiniamBekele/Project.git")
        source_checkout(source / "fork", "https://github.com/biniambekele/fork.git")
        source_checkout(source / "third-owner", "https://github.com/another-owner/Project.git")
        source_checkout(source / "transferred", "https://github.com/andornaut/transferred.git")
        source_checkout(source / "foreign-host", "https://example.invalid/andornaut/foreign-host.git")
        source_checkout(source / "no-origin")
        source_checkout(source / "duplicate" / "nested", "https://github.com/andornaut/nested.git")
        outside = tmp_path / "outside"
        source_checkout(outside, "https://github.com/andornaut/outside.git")
        (source / "directory-link").symlink_to(outside, target_is_directory=True)
        original = tmp_path / "original"
        source_checkout(original, "ssh://git@github.com/andornaut/worktree.git")
        source_git(
            original,
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "Initial",
        )
        source_git(original, "worktree", "add", "--detach", str(source / "worktree"))

        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--list-repos"])
        metadata = {
            "andornaut/archived": ("andornaut/archived", True, False),
            "andornaut/project": ("andornaut/project", False, False),
            "andornaut/transferred": ("another-owner/transferred", False, False),
            "andornaut/worktree": ("andornaut/worktree", False, False),
            "biniambekele/fork": ("biniambekele/fork", False, True),
            "biniambekele/project": ("biniambekele/Project", False, False),
        }
        seen = []

        def gh(command, endpoint):
            assert command == "api"
            slug = endpoint.removeprefix("repos/")
            seen.append(slug)
            name, archived, fork = metadata[slug]
            return json.dumps({"full_name": name, "archived": archived, "fork": fork})

        monkeypatch.setattr(github, "gh", gh)
        monkeypatch.setattr(cd, "check", raising(AssertionError("listing must not fetch repository findings")))

        assert cd.main() == 0
        assert capsys.readouterr().out.splitlines() == [
            "andornaut/project",
            "andornaut/worktree",
            "biniambekele/Project",
        ]
        assert sorted(seen) == sorted(metadata)

    def test_explicit_source_honors_exclude_and_refuses_empty_sweep(self, monkeypatch, tmp_path, capsys):
        source_checkout(tmp_path / "gog", "https://github.com/andornaut/gog")
        source_checkout(tmp_path / "other", "https://github.com/biniambekele/gog")

        def gh(command, endpoint):
            return json.dumps({"full_name": endpoint.removeprefix("repos/"), "archived": False, "fork": False})

        monkeypatch.setattr(github, "gh", gh)
        args = ["check-drift.py", "--source-dir", str(tmp_path), "--list-repos"]
        monkeypatch.setattr(cd.sys, "argv", args)
        assert cd.main() == 0
        assert capsys.readouterr().out == "andornaut/gog\nbiniambekele/gog\n"

        args.extend(["--exclude", "gog"])
        assert cd.main() == 0
        assert capsys.readouterr().out == "biniambekele/gog\n"

        args.extend(["--exclude", "BiniamBekele/GOG"])
        assert cd.main() == 2
        assert capsys.readouterr().out == ""

    def test_a_broken_checkout_aborts_before_printing_a_partial_listing(self, monkeypatch, tmp_path, capsys):
        source_checkout(tmp_path / "gog", "https://github.com/andornaut/gog")
        broken = tmp_path / "broken"
        broken.mkdir()
        (broken / ".git").write_text("gitdir: missing\n")
        monkeypatch.setattr(github, "gh", raising(AssertionError("broken discovery must prevent repository API calls")))
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--source-dir", str(tmp_path), "--list-repos"])

        assert cd.main() == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "broken" in captured.err

    def test_an_unavailable_origin_prevents_a_partial_listing(self, monkeypatch, tmp_path, capsys):
        source_checkout(tmp_path / "project", "https://github.com/andornaut/project")
        source_checkout(tmp_path / "missing", "https://github.com/biniambekele/missing")

        def gh(command, endpoint):
            if endpoint == "repos/biniambekele/missing":
                raise github.GhError("HTTP 404 for biniambekele/missing")
            return json.dumps({"full_name": "andornaut/project", "archived": False, "fork": False})

        monkeypatch.setattr(github, "gh", gh)
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--source-dir", str(tmp_path), "--list-repos"])

        assert cd.main() == 2
        captured = capsys.readouterr()
        assert captured.out == ""
        assert "biniambekele/missing" in captured.err

    def test_all_remote_listing_bypasses_source_discovery(self, monkeypatch, capsys):
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--all-remote", "--list-repos"])
        monkeypatch.setattr(
            inventory, "source_repositories", raising(AssertionError("hosted mode must not scan locally"))
        )

        listings = {
            "users/andornaut/repos?per_page=100&type=owner": "andornaut/project\nandornaut/tool\n",
            "users/biniambekele/repos?per_page=100&type=owner": "biniambekele/project\n",
        }
        seen = []

        def gh(command, endpoint, *args):
            assert command == "api"
            assert args == ("--paginate", "--jq", ".[] | select(.archived==false and .fork==false) | .full_name")
            seen.append(endpoint)
            return listings[endpoint]

        monkeypatch.setattr(github, "gh", gh)

        assert cd.main() == 0
        assert capsys.readouterr().out == "andornaut/project\nandornaut/tool\nbiniambekele/project\n"
        assert sorted(seen) == sorted(listings)
