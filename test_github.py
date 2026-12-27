"""Unit tests for drift/github.py."""

import json

import pytest

from drift import github, inventory
from test_support import READ_ONLY, StubResult, cd, raising, run_returning


class TestGhDistinguishesAbsenceFromFailure:
    """A query that did not arrive must not be read as a repository lacking something."""

    def test_a_404_is_an_answer_when_the_caller_allows_one(self, monkeypatch):
        monkeypatch.setattr(github.subprocess, "run", run_returning(StubResult(1, "", "gh: Not Found (HTTP 404)")))
        assert github.gh("api", "whatever", allow_missing=True) is None

    def test_a_404_raises_without_retrying_where_the_caller_expects_an_answer(self, monkeypatch):
        run = run_returning(StubResult(1, "", "gh: Not Found (HTTP 404)"))
        monkeypatch.setattr(github.subprocess, "run", run)
        try:
            github.gh("api", "whatever")
        except github.GhError:
            assert len(run.calls) == 1
            return
        raise AssertionError("a 404 must raise unless the caller allows a missing file")

    def test_a_failure_is_retried_and_then_raises(self, monkeypatch):
        run = run_returning(StubResult(1, "", "HTTP 403: rate limit exceeded"))
        monkeypatch.setattr(github.subprocess, "run", run)
        monkeypatch.setattr(github.time, "sleep", lambda _: None)
        try:
            github.gh("api", "whatever", allow_missing=True)
        except github.GhError:
            assert len(run.calls) == github.ATTEMPTS
            return
        raise AssertionError("a rate limited call must raise rather than read as absence")

    def test_a_retry_that_succeeds_returns_its_output(self, monkeypatch):
        run = run_returning(StubResult(1, "", "HTTP 502"), StubResult(0, "Go\n"))
        monkeypatch.setattr(github.subprocess, "run", run)
        monkeypatch.setattr(github.time, "sleep", lambda _: None)
        assert github.gh("api", "whatever") == "Go\n"

    def test_a_timeout_is_retried_and_then_names_the_request_and_limit(self, monkeypatch):
        run = run_returning(
            github.subprocess.TimeoutExpired("gh", 60),
            github.subprocess.TimeoutExpired("gh", 60),
            github.subprocess.TimeoutExpired("gh", 60),
        )
        sleeps = []
        monkeypatch.setattr(github.subprocess, "run", run)
        monkeypatch.setattr(github.time, "sleep", sleeps.append)

        with pytest.raises(github.GhError, match=r"gh api whatever: 60-second timeout"):
            github.gh("api", "whatever")

        assert len(run.calls) == github.ATTEMPTS
        assert [kwargs["timeout"] for kwargs in run.kwargs] == [60] * github.ATTEMPTS
        assert sleeps == [1, 2]

    def test_a_timeout_can_retry_into_a_successful_answer(self, monkeypatch):
        run = run_returning(github.subprocess.TimeoutExpired("gh", 60), StubResult(0, "Go\n"))
        sleeps = []
        monkeypatch.setattr(github.subprocess, "run", run)
        monkeypatch.setattr(github.time, "sleep", sleeps.append)

        assert github.gh("api", "whatever") == "Go\n"
        assert len(run.calls) == 2
        assert [kwargs["timeout"] for kwargs in run.kwargs] == [60, 60]
        assert sleeps == [1]


class TestAFailedQueryCannotReduceTheSweep:
    def test_holds_language_raises_rather_than_reporting_the_language_absent(self, monkeypatch):
        monkeypatch.setattr(github.subprocess, "run", run_returning(StubResult(1, "", "HTTP 403: rate limit exceeded")))
        monkeypatch.setattr(github.time, "sleep", lambda _: None)
        try:
            github.holds_language("faramir", "Go")
        except github.GhError:
            return
        raise AssertionError("a failed languages query must not read as the language being absent")

    def test_workflow_names_still_allows_a_repository_with_no_workflows(self, monkeypatch):
        monkeypatch.setattr(github, "tree_paths", lambda repo: {".github/workflows": "tree"})
        monkeypatch.setattr(github.subprocess, "run", run_returning(StubResult(1, "", "gh: Not Found (HTTP 404)")))
        assert github.workflow_names("whatever") == []

    def test_an_empty_owner_listing_cannot_shrink_the_hosted_sweep(self, monkeypatch):
        run = run_returning(StubResult(0, "andornaut/project\n"), StubResult(0, ""))
        monkeypatch.setattr(github.subprocess, "run", run)
        with pytest.raises(github.GhError, match="listing for @biniambekele came back empty"):
            inventory.repositories()


class TestNamesAreReadOneToALine:
    """gh answers one name to a line, and a name can hold a space."""

    def test_a_language_name_holding_a_space_is_still_found(self, monkeypatch):
        monkeypatch.setattr(github.subprocess, "run", run_returning(StubResult(0, "Jupyter Notebook\nPython\n")))
        assert github.holds_language("whatever", "Jupyter Notebook")

    def test_a_workflow_name_holding_a_space_survives_whole(self, monkeypatch):
        monkeypatch.setattr(github, "tree_paths", lambda repo: {".github/workflows": "tree"})
        monkeypatch.setattr(github.subprocess, "run", run_returning(StubResult(0, "my workflow.yml\nREADME.md\n")))
        assert github.workflow_names("whatever") == ["my workflow.yml"]


class TestContentEnvelope:
    def test_invalid_base64_is_an_api_protocol_error(self):
        with pytest.raises(github.GhError, match=r"invalid base64 content envelope for o/r: README.md"):
            github.decode("o/r", "README.md", "not base64!")

    def test_invalid_utf8_is_a_path_aware_content_error(self):
        with pytest.raises(github.ContentError) as caught:
            github.decode("o/r", "README.md", "/w==")
        assert caught.value.path == "README.md"
        assert "invalid UTF-8" in caught.value.cause

    def test_base64_envelope_whitespace_is_accepted(self):
        assert github.decode("o/r", "README.md", "aGVs\nbG8=\n") == "hello"


class TestTokenSettings:
    @pytest.mark.parametrize(
        "stderr",
        [
            "gh: Resource not accessible by integration (HTTP 403)",
            "gh: You must have repository read permissions. (HTTP 403)",
            "gh: Must have admin rights to Repository. (HTTP 403)",
            "gh: Not Found (HTTP 404)",
        ],
    )
    def test_a_lack_of_access_is_unread_without_retrying(self, monkeypatch, stderr):
        run = run_returning(StubResult(1, "", stderr))
        monkeypatch.setattr(github.subprocess, "run", run)
        assert github.workflow_permissions("a/b") is None
        assert len(run.calls) == 1

    @pytest.mark.parametrize(
        "stderr", ["gh: API rate limit exceeded (HTTP 403)", "Resource not accessible by (HTTP 500)"]
    )
    def test_any_other_failure_is_retried_and_ends_the_sweep(self, monkeypatch, stderr):
        run = run_returning(StubResult(1, "", stderr))
        monkeypatch.setattr(github.subprocess, "run", run)
        monkeypatch.setattr(github.time, "sleep", lambda _: None)
        with pytest.raises(github.GhError):
            github.workflow_permissions("a/b")
        assert len(run.calls) == github.ATTEMPTS

    def test_readable_settings_are_returned(self, monkeypatch):
        monkeypatch.setattr(github.subprocess, "run", run_returning(StubResult(stdout=json.dumps(READ_ONLY))))
        assert github.workflow_permissions("a/b") == READ_ONLY

    @pytest.mark.parametrize("answer", ["{", "[]", '{"default_workflow_permissions": "read"}'])
    def test_malformed_settings_are_api_protocol_errors(self, monkeypatch, answer):
        monkeypatch.setattr(github, "gh", lambda *args, **kwargs: answer)
        with pytest.raises(github.GhError, match="invalid workflow permissions for a/b"):
            github.workflow_permissions("a/b")


class TestTreePaths:
    @staticmethod
    def answer(monkeypatch, body):
        run = run_returning(StubResult(stdout=body))
        monkeypatch.setattr(github.subprocess, "run", run)
        return run

    def test_every_entry_comes_from_one_call_with_its_type(self, monkeypatch):
        tree = [{"path": "a", "type": "tree"}, {"path": "a/b", "type": "blob"}, {"path": "s", "type": "commit"}]
        run = self.answer(monkeypatch, json.dumps({"truncated": False, "tree": tree}))
        assert github.tree_paths("o/r") == {"a": "tree", "a/b": "blob", "s": "commit"}
        assert run.calls == [["gh", "api", "repos/o/r/git/trees/HEAD?recursive=1"]]

    def test_a_repository_with_no_commits_holds_nothing(self, monkeypatch):
        monkeypatch.setattr(
            github.subprocess, "run", run_returning(StubResult(1, "", "gh: Git Repository is empty. (HTTP 409)"))
        )
        monkeypatch.setattr(github.time, "sleep", lambda _: None)
        assert github.tree_paths("o/r") == {}

    def test_any_other_failure_to_read_the_tree_ends_the_sweep(self, monkeypatch):
        monkeypatch.setattr(github.subprocess, "run", run_returning(StubResult(1, "", "HTTP 500")))
        monkeypatch.setattr(github.time, "sleep", lambda _: None)
        with pytest.raises(github.GhError):
            github.tree_paths("o/r")

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            pytest.param("a/b", True, id="listed-file"),
            pytest.param("a", True, id="listed-directory"),
            pytest.param("s", True, id="submodule-itself"),
            pytest.param("s/x/y", True, id="behind-a-submodule"),
            pytest.param("link/x", True, id="behind-a-symlink"),
            pytest.param("a/c", False, id="absent-from-a-listed-directory"),
            pytest.param("c", False, id="absent"),
        ],
    )
    def test_only_a_path_the_tree_rules_out_is_not_asked_for(self, monkeypatch, path, expected):
        entries = {"a": "tree", "a/b": "blob", "s": "commit", "link": "blob"}
        monkeypatch.setattr(github, "tree_paths", lambda repo: entries)
        asked = []
        monkeypatch.setattr(github, "gh", lambda *args, **kwargs: asked.append(args) or "")
        github.fetch("o/r", path)
        assert bool(asked) is expected

    def test_a_repository_with_no_workflows_directory_is_not_asked_to_list_it(self, monkeypatch):
        monkeypatch.setattr(github, "tree_paths", lambda repo: {".github": "tree"})
        monkeypatch.setattr(github, "gh", raising(AssertionError("the listing must not be asked for")))
        assert github.workflow_names("o/r") == []

    def test_a_truncated_tree_ends_the_run_as_incomplete(self, monkeypatch, capsys):
        self.answer(monkeypatch, '{"truncated": true, "tree": []}')
        monkeypatch.setattr(cd.sys, "argv", ["check-drift.py", "--repo", "o/r"])
        assert cd.main() == 2
        assert "truncated" in capsys.readouterr().err

    @pytest.mark.parametrize("body", ['{"truncated": true, "tree": []}', "{}", "not json"])
    def test_a_tree_that_cannot_be_read_whole_is_unknown(self, monkeypatch, body):
        self.answer(monkeypatch, body)
        with pytest.raises(github.GhError):
            github.tree_paths("o/r")

    @pytest.mark.parametrize(
        "body",
        [
            "[]",
            '{"truncated": false, "tree": {}}',
            '{"truncated": false, "tree": [null]}',
        ],
    )
    def test_invalid_tree_envelope_shapes_are_protocol_errors(self, monkeypatch, body):
        self.answer(monkeypatch, body)
        with pytest.raises(github.GhError, match="invalid file tree for o/r"):
            github.tree_paths("o/r")


def test_repository_reads_use_the_qualified_owner_and_name(monkeypatch):
    run = run_returning(StubResult(0, "body"), StubResult(0, "Shell\n"), StubResult(0, "ci.yml\n"))
    monkeypatch.setattr(github.subprocess, "run", run)
    monkeypatch.setattr(github, "tree_paths", lambda repo: {"README.md": "blob", ".github/workflows": "tree"})

    assert github.fetch("other/project", "README.md") == "body"
    assert github.holds_language("other/project", "Shell")
    assert github.workflow_names("other/project") == ["ci.yml"]
    assert [args[2] for args in run.calls] == [
        "repos/other/project/contents/README.md",
        "repos/other/project/languages",
        "repos/other/project/contents/.github/workflows",
    ]
