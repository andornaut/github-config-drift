"""Unit tests for drift/dependabot.py."""

import pytest

from drift import dependabot, github
from test_support import dependabot_yml


def coverage(files, *entries):
    """The complaints about a repository holding `files` and these entries."""
    if entries:
        files = {**files, ".github/dependabot.yml": dependabot_yml(*entries)}
    found = dependabot.dependabot_findings(files.__getitem__, list(files))
    return found[0][1].splitlines() if found else []


DEPENDS = '{"dependencies": {"a": "1.0.0"}}'


class TestDependabotCoverage:
    def test_a_nested_manifest_with_no_entry_is_named_beside_the_covered_one(self):
        files = {"package.json": DEPENDS, "tests/e2e/package.json": DEPENDS}
        assert coverage(files, ("npm", "/")) == ["no npm entry for /tests/e2e (tests/e2e/package.json)"]

    def test_a_repository_with_no_dependabot_file_is_told_each_entry_it_lacks(self):
        files = {"go.mod": "", ".github/workflows/test.yml": ""}
        assert coverage(files) == [
            "no github-actions entry for /, and the repository has workflows",
            "no gomod entry for / (go.mod)",
        ]

    @pytest.mark.parametrize("directory", ["/", "/.github/workflows"])
    def test_either_spelling_covers_the_workflows(self, directory):
        assert coverage({".github/workflows/a.yml": ""}, ("github-actions", directory)) == []

    def test_an_entry_of_another_ecosystem_does_not_cover_a_manifest(self):
        assert coverage({"go.mod": "", "Cargo.toml": ""}, ("cargo", "/")) == ["no gomod entry for / (go.mod)"]

    @pytest.mark.parametrize(
        ("name", "ecosystem"),
        [
            ("Cargo.toml", "cargo"),
            ("go.mod", "gomod"),
            ("Gemfile", "bundler"),
            ("x.gemspec", "bundler"),
            ("requirements-dev.txt", "pip"),
            ("requirements.in", "uv"),
            ("Pipfile", "pip"),
            (".gitmodules", "gitsubmodule"),
            ("composer.json", "composer"),
            ("pom.xml", "maven"),
            ("build.gradle.kts", "gradle"),
            ("x.csproj", "nuget"),
            ("main.tf", "terraform"),
        ],
    )
    def test_each_manifest_name_asks_for_its_ecosystem(self, name, ecosystem):
        assert coverage({name: ""}, (ecosystem, "/")) == []
        assert len(coverage({name: ""})) == 1

    def test_bun_covers_a_package_json(self):
        assert coverage({"package.json": DEPENDS}, ("bun", "/")) == []

    @pytest.mark.parametrize(
        ("pattern", "expected"),
        [("/.github/actions/*", []), ("/**", []), ("/.github/*", 2)],
    )
    def test_directories_take_a_glob(self, pattern, expected):
        files = {".github/actions/a/action.yml": "runs:\n  steps:\n    - uses: a/b@v1.0.0\n"}
        complaints = coverage(files, ("github-actions", [pattern]))
        assert (len(complaints) if expected else complaints) == expected

    def test_the_singular_directory_takes_no_glob(self):
        assert coverage({"a/go.mod": ""}, ("gomod", "/*")) == [
            "no gomod entry for /a (a/go.mod)",
            "the gomod entry names no directory, or a glob outside `directories`",
        ]

    @pytest.mark.parametrize(
        "path", ["node_modules/a", "vendor/a", "third_party/a", "fixtures/a", "a/__fixtures__", "testdata"]
    )
    def test_a_manifest_nobody_here_maintains_needs_no_entry(self, path):
        assert coverage({f"{path}/go.mod": ""}) == []

    def test_an_entry_naming_an_unmaintained_manifest_still_counts_it(self):
        assert coverage({"vendor/go.mod": ""}, ("gomod", "/vendor")) == []

    @pytest.mark.parametrize(
        ("path", "empty", "declaring"),
        [
            ("package.json", '{"peerDependencies": {"a": "1"}}', DEPENDS),
            ("package.json", "{}", '{"devDependencies": {"a": "1"}}'),
            ("package.json", "{}", '{"optionalDependencies": {"a": "1"}}'),
            ("pyproject.toml", "[tool.ruff]", '[project]\ndependencies = ["a"]'),
            ("pyproject.toml", "[project]", '[project.optional-dependencies]\nd = ["a"]'),
            ("pyproject.toml", "[project]", '[dependency-groups]\nd = ["a"]'),
            ("pyproject.toml", "[project]", '[build-system]\nrequires = ["a"]'),
            ("pyproject.toml", "[project]", '[tool.poetry]\nname = "a"'),
            ("setup.cfg", "[flake8]\n", "[options]\ninstall_requires =\n    a\n"),
            ("Dockerfile", "# notes\n", "FROM alpine:3\n"),
            ("a.Containerfile", "", "from alpine:3\n"),
            ("compose.yaml", "services:\n  a:\n    build: .\n", "services:\n  a:\n    image: a:1\n"),
            ("action.yml", "runs:\n  using: composite\n", "    - uses: a/b@v1.0.0\n"),
        ],
    )
    def test_only_a_manifest_declaring_something_to_update_needs_an_entry(self, path, empty, declaring):
        assert coverage({path: empty}) == []
        assert len(coverage({path: declaring})) == 1

    def test_a_dockerignore_file_is_not_a_dockerfile(self):
        assert coverage({"Dockerfile.dockerignore": "FROM\n"}) == []

    def test_a_covered_manifest_is_not_read(self):
        def read(path):
            assert path == ".github/dependabot.yml"
            return dependabot_yml(("npm", "/"))

        assert dependabot.dependabot_findings(read, ["package.json", ".github/dependabot.yml"]) == []

    @pytest.mark.parametrize(
        ("root", "extra"),
        [
            pytest.param('{"workspaces": ["packages/*"]}', {}, id="list"),
            pytest.param('{"workspaces": {"packages": ["./packages/*/"]}}', {}, id="object"),
            pytest.param("{}", {"pnpm-workspace.yaml": "packages:\n  - packages/*\n"}, id="pnpm"),
        ],
    )
    def test_an_npm_workspace_member_is_covered_by_its_root(self, root, extra):
        files = {"package.json": root, "packages/a/package.json": DEPENDS, "other/package.json": DEPENDS, **extra}
        assert coverage(files, ("npm", "/")) == ["no npm entry for /other (other/package.json)"]

    def test_an_excluded_workspace_member_needs_its_own_entry(self):
        root = '{"workspaces": ["packages/*", "!packages/b"]}'
        files = {"package.json": root, "packages/a/package.json": DEPENDS, "packages/b/package.json": DEPENDS}
        assert coverage(files, ("npm", "/")) == ["no npm entry for /packages/b (packages/b/package.json)"]

    def test_a_workspace_whose_root_is_uncovered_covers_nothing(self):
        files = {"package.json": '{"workspaces": ["a"]}', "a/package.json": DEPENDS}
        assert coverage(files) == ["no npm entry for /a (a/package.json)"]

    def test_a_cargo_workspace_member_is_covered_unless_excluded(self):
        root = '[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/b"]'
        files = {"Cargo.toml": root, "crates/a/Cargo.toml": "", "crates/b/Cargo.toml": ""}
        assert coverage(files, ("cargo", "/")) == ["no cargo entry for /crates/b (crates/b/Cargo.toml)"]

    @pytest.mark.parametrize("path", ["docs/requirements.txt", "requirements/dev.txt", "requirements/dev.in"])
    def test_a_pip_entry_reads_requirements_one_directory_down(self, path):
        assert coverage({path: ""}, ("pip", "/")) == []

    @pytest.mark.parametrize("path", ["a/b/requirements.txt", "docs/pyproject.toml"])
    def test_a_pip_entry_reads_no_further(self, path):
        files = {path: '[project]\ndependencies = ["a"]'}
        assert len(coverage(files, ("pip", "/"))) == 2

    def test_an_entry_with_no_manifest_is_named(self):
        assert coverage({"go.mod": ""}, ("gomod", "/"), ("cargo", "/")) == ["the cargo entry for / has no manifest"]

    def test_each_listed_directory_needs_a_manifest(self):
        assert coverage({"a/go.mod": ""}, ("gomod", ["/a", "/b"])) == ["the gomod entry for /b has no manifest"]

    def test_a_github_actions_entry_with_nothing_to_read_is_named(self):
        assert coverage({}, ("github-actions", "/")) == ["the github-actions entry for / has no manifest"]

    def test_an_entry_this_cannot_check_is_said_rather_than_passed(self):
        assert coverage({}, ("elm", "/")) == ["cannot check the elm entry: MANIFESTS does not list its files"]

    def test_an_entry_naming_no_directory_is_named(self):
        files = {".github/dependabot.yml": "updates:\n  - package-ecosystem: gomod\n"}
        assert coverage(files) == ["the gomod entry names no directory, or a glob outside `directories`"]

    @pytest.mark.parametrize("text", ["", "updates: 1\n", "updates:\n  - gomod\n"])
    def test_a_file_with_no_list_of_updates_is_reported(self, text):
        assert coverage({".github/dependabot.yml": text}) == ["no list of updates"]

    def test_a_docker_entry_over_kubernetes_yaml_has_its_manifest(self):
        files = {"k8s/pod.yaml": "apiVersion: v1\nkind: Pod\n", "other/a.yaml": "a: 1\n"}
        assert coverage(files, ("docker", ["/k8s", "/other"])) == ["the docker entry for /other has no manifest"]


class TestContentBoundaries:
    def test_malformed_dependabot_yaml_names_its_path_and_cause(self):
        files = {".github/dependabot.yml": "updates: [\n"}
        with pytest.raises(github.ContentError) as caught:
            dependabot.dependabot_findings(files.__getitem__, list(files))
        assert caught.value.path == ".github/dependabot.yml"
        assert "ParserError" in caught.value.cause

    def test_a_non_mapping_package_manifest_names_its_path(self):
        with pytest.raises(github.ContentError) as caught:
            dependabot.has_nothing_to_update("package.json", "[]")
        assert caught.value.path == "package.json"
        assert caught.value.cause == "expected a mapping"

    def test_a_wrong_pyproject_shape_names_its_path_and_field(self):
        with pytest.raises(github.ContentError) as caught:
            dependabot.has_nothing_to_update("pyproject.toml", "project = []\n")
        assert caught.value.path == "pyproject.toml"
        assert caught.value.cause == "project must be a mapping"

    def test_a_wrong_workspace_shape_names_its_path_and_field(self):
        files = {"package.json": '{"workspaces": 1}', "a/package.json": DEPENDS}
        with pytest.raises(github.ContentError) as caught:
            coverage(files, ("npm", "/"))
        assert caught.value.path == "package.json"
        assert caught.value.cause == "workspaces must be a list or a mapping"

    def test_a_wrong_update_shape_preserves_its_path_and_field(self):
        files = {".github/dependabot.yml": 'updates:\n  - package-ecosystem: []\n    directory: "/"\n'}
        with pytest.raises(github.ContentError) as caught:
            coverage(files)
        assert caught.value.path == ".github/dependabot.yml"
        assert caught.value.cause == "package-ecosystem must be a name"
