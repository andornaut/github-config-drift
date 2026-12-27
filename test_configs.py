"""Unit tests for drift/configs.py."""

import tomllib
from pathlib import Path

import pytest
import yaml

from drift import configs, github

CANON = """
ignores:
  - "**/node_modules/**"
  - AGENTS.md
  - CLAUDE.md
config:
  MD013: false
"""


class TestDroppedIgnores:
    """An entry canon names is required; a repository may add to the list."""

    @pytest.mark.parametrize(
        ("theirs", "expected"),
        [
            pytest.param(
                CANON.replace("  - CLAUDE.md", '  - CLAUDE.md\n  - "fixtures/**"'),
                [],
                id="an-added-entry-is-not-drift",
            ),
            pytest.param(
                "ignores:\n  - AGENTS.md\nconfig:\n  MD013: false\n",
                ["**/node_modules/**", "CLAUDE.md"],
                id="every-dropped-entry-is-named",
            ),
        ],
    )
    def test_the_entries_a_repository_no_longer_names_are_reported(self, theirs, expected):
        assert configs.dropped_ignores(CANON, theirs) == expected

    @pytest.mark.parametrize(
        ("entries", "expected"),
        [
            pytest.param(
                ['".agents/*"', '".agents/!(skills)/**"'],
                [],
                id="the-skills-pair-satisfies-it",
            ),
            pytest.param(
                ['".agents/*"'],
                [".agents/**"],
                id="half-the-pair-does-not-satisfy-it",
            ),
        ],
    )
    def test_an_entry_with_alternatives_takes_any_whole_spelling(self, entries, expected):
        """The agent directory is ignored whole, or all but the skills, and canon names the first.

        A repository committing its skills wants them linted, so the pair is not
        drift. Half the pair is: it leaves every other subdirectory linted.
        """
        canon = 'ignores:\n  - ".agents/**"\n'
        theirs = "ignores:\n" + "".join(f"  - {e}\n" for e in entries) if entries else "config: {}"
        assert configs.dropped_ignores(canon, theirs) == expected

    def test_the_shipped_canon_names_the_entries_that_matter(self):
        """The list the sweep enforces, read from the file it ships rather than a fixture."""
        canon = (Path(__file__).parent / "configs" / "markdown" / "markdownlint-cli2.yaml").read_text()
        assert configs.dropped_ignores(canon, "config: {}") == [
            "**/node_modules/**",
            ".agents/**",
            ".claude/**",
            ".codex/**",
            "AGENTS.md",
            "CLAUDE.md",
            "GEMINI.md",
        ]


class TestStrip:
    """The keys a repository may set locally are dropped before the comparison."""

    @pytest.mark.parametrize(
        ("tree", "paths", "expected"),
        [
            pytest.param(
                {"target-version": "py312", "line-length": 120},
                (("target-version",),),
                {"line-length": 120},
                id="a-top-level-key-is-dropped",
            ),
            pytest.param(
                {"lint": {"select": ["E"]}},
                (("format", "quote-style"),),
                {"lint": {"select": ["E"]}},
                id="a-path-whose-parent-is-absent-changes-nothing",
            ),
            pytest.param(
                {"linters": {"settings": ["gosec"]}},
                (("linters", "settings", "gosec", "excludes"),),
                {"linters": {"settings": ["gosec"]}},
                id="a-parent-part-way-down-a-deep-path-that-is-not-a-mapping-changes-nothing",
            ),
        ],
    )
    def test_only_the_declared_local_keys_are_dropped(self, tree, paths, expected):
        assert configs.strip(tree, paths) == expected


class TestPrettierEntries:
    """The prettier entry is shared; the eslint entries name a repository's own types."""

    @pytest.mark.parametrize(
        ("tree", "expected"),
        [
            pytest.param(
                {"*": "prettier --write --ignore-unknown", "*.{js,ts}": "eslint --fix"},
                {"*": "prettier --write --ignore-unknown"},
                id="an-eslint-entry-is-the-repositorys-own",
            ),
            pytest.param(
                {"*.{js,ts}": ["eslint --fix", "prettier --write"]},
                {"*.{js,ts}": ["eslint --fix", "prettier --write"]},
                id="a-command-list-is-read-for-prettier-too",
            ),
        ],
    )
    def test_only_the_entries_running_prettier_are_compared(self, tree, expected):
        assert configs.prettier_entries(tree) == expected


class TestLocalRules:
    """Govet and tparallel names are dropped; shared linters in mixed rules remain compared."""

    def test_the_rules_a_repository_marks_as_its_own_are_dropped(self):
        tree = {
            "linters": {
                "exclusions": {
                    "rules": [
                        {"linters": ["govet"], "path": "x.go"},
                        {"linters": ["tparallel"], "path": "y.go"},
                        {"linters": ["errcheck"], "path": "z.go"},
                        {"path": "w.go"},
                    ]
                }
            }
        }
        assert configs.local_rules(tree)["linters"]["exclusions"]["rules"] == [
            {"linters": ["errcheck"], "path": "z.go"},
            {"path": "w.go"},
        ]

    def test_a_mixed_rule_keeps_shared_linters_while_local_and_empty_rules_keep_their_behavior(self):
        tree = {
            "linters": {
                "exclusions": {
                    "rules": [
                        {"linters": ["govet", "errcheck"], "path": "mixed.go"},
                        {"linters": ["govet", "tparallel"], "path": "local.go"},
                        {"linters": [], "path": "empty.go"},
                    ]
                }
            }
        }
        assert configs.local_rules(tree)["linters"]["exclusions"]["rules"] == [
            {"linters": ["errcheck"], "path": "mixed.go"},
            {"linters": [], "path": "empty.go"},
        ]


GO_RULE = "linters:\n  exclusions:\n    rules:\n      - linters: [govet]\n        path: x.go\n"


NO_GO_RULES = "linters:\n  exclusions:\n    rules: []\n"


class TestCompareStructured:
    """What counts as a difference, and what a repository is allowed to set itself."""

    def test_a_difference_confined_to_a_local_key_is_not_drift(self):
        canon = '[lint]\nselect = ["E"]\n\n[lint.per-file-ignores]\n"a.py" = ["S101"]\n'
        theirs = '[lint]\nselect = ["E"]\n\n[lint.per-file-ignores]\n"b.py" = ["T201"]\n'
        assert configs.compare_structured("python", canon, theirs, tomllib.loads, configs.PYTHON_LOCAL) is None

    def test_a_difference_in_a_shared_key_is_reported_as_a_diff(self):
        diff = configs.compare_structured(
            "python",
            '[lint]\nselect = ["E"]\n',
            '[lint]\nselect = ["E", "F"]\n',
            tomllib.loads,
            configs.PYTHON_LOCAL,
        )
        assert "--- canon" in diff
        assert "+++ repository" in diff
        assert "+  - F" in diff

    def test_a_go_rule_a_repository_marks_as_its_own_is_not_drift(self):
        assert configs.compare_structured("go", NO_GO_RULES, GO_RULE, yaml.safe_load, configs.GO_LOCAL) is None

    def test_the_same_rule_is_drift_where_the_language_is_not_go(self):
        assert (
            configs.compare_structured("markdown", NO_GO_RULES, GO_RULE, yaml.safe_load, configs.MARKDOWN_LOCAL)
            is not None
        )


class TestConfigFindings:
    """One lint config a repository does carry."""

    def test_markdown_reports_the_diff_and_the_dropped_entries_together(self):
        theirs = "config:\n  MD013: true\n"
        found = configs.config_findings(
            yaml.safe_load, configs.MARKDOWN_LOCAL, "markdown", ".markdownlint-cli2.yaml", CANON, theirs
        )
        assert [label for label, _ in found] == [".markdownlint-cli2.yaml", ".markdownlint-cli2.yaml"]
        assert "MD013" in found[0][1]
        assert found[1][1] == "ignores no longer names: **/node_modules/**, AGENTS.md, CLAUDE.md"

    def test_only_markdown_is_asked_about_its_ignore_list(self):
        theirs = "config:\n  MD013: false\n"
        found = configs.config_findings(yaml.safe_load, configs.MARKDOWN_LOCAL, "go", ".golangci.yml", CANON, theirs)
        assert found == []


class TestConfigContentBoundaries:
    def test_a_non_mapping_repository_config_names_its_path(self):
        with pytest.raises(github.ContentError) as caught:
            configs.config_findings(yaml.safe_load, configs.GO_LOCAL, "go", ".golangci.yml", NO_GO_RULES, "[]")
        assert caught.value.path == ".golangci.yml"
        assert caught.value.cause == "expected a mapping"

    @pytest.mark.parametrize(
        ("text", "cause"),
        [
            ("linters: []\n", "linters must be a mapping"),
            ("linters:\n  exclusions:\n    rules: {}\n", "linters.exclusions.rules must be a list"),
            (
                "linters:\n  exclusions:\n    rules:\n      - linters: govet\n",
                "each Go exclusion rule's linters must be a list of names",
            ),
        ],
    )
    def test_wrong_nested_go_shapes_are_content_errors(self, text, cause):
        with pytest.raises(github.ContentError) as caught:
            configs.config_findings(yaml.safe_load, configs.GO_LOCAL, "go", ".golangci.yml", NO_GO_RULES, text)
        assert caught.value.path == ".golangci.yml"
        assert caught.value.cause == cause

    def test_a_markdown_ignore_shape_is_a_content_error(self):
        with pytest.raises(github.ContentError) as caught:
            configs.config_findings(
                yaml.safe_load,
                configs.MARKDOWN_LOCAL,
                "markdown",
                ".markdownlint-cli2.yaml",
                CANON,
                "ignores: {}\n",
            )
        assert caught.value.path == ".markdownlint-cli2.yaml"
        assert caught.value.cause == "ignores must be a list of patterns"

    def test_a_config_parser_failure_names_its_path_and_cause(self):
        with pytest.raises(github.ContentError) as caught:
            configs.config_findings(
                yaml.safe_load, configs.GO_LOCAL, "go", ".golangci.yml", NO_GO_RULES, "linters: [\n"
            )
        assert caught.value.path == ".golangci.yml"
        assert "ParserError" in caught.value.cause


class TestAbsentConfigFindings:
    """A lint config a repository does not carry, where one is expected."""

    def test_the_languages_are_not_asked_for_where_every_config_is_there(self):
        asked = []

        def holds(language):
            asked.append(language)
            return True

        assert configs.absent_config_findings(holds, {"go", "python", "markdown"}) == []
        assert asked == []
