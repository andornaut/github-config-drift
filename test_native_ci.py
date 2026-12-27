"""Native helper and CI command contracts."""

import subprocess
from pathlib import Path

import pytest
import yaml


@pytest.mark.parametrize("bad", ["tests/container/check-stock", "tests/container/markdown"])
def test_native_syntax_checks_parse_each_later_file(tmp_path, bad):
    root = Path(__file__).parent
    paths = [
        "tests/container/stock",
        "tests/container/check-stock",
        "tests/container/python",
        "tests/container/markdown",
    ]
    for name in paths:
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("#!/bin/sh\ntrue\n")
    (tmp_path / "tests/container/python").write_text((root / "tests/container/python").read_text())
    (tmp_path / bad).write_text("#!/bin/sh\nif then\n")
    result = subprocess.run(
        ["/bin/sh", "tests/container/python", "lint"], cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert bad in result.stderr


def test_archive_build_target_is_retired():
    root = Path(__file__).parent
    result = subprocess.run(["/usr/bin/make", "-n", "build"], cwd=root, capture_output=True, text=True, check=False)
    assert result.returncode != 0


def test_release_publishes_without_an_archive():
    root = Path(__file__).parent
    text = (root / ".github/workflows/release.yml").read_text()
    document = yaml.safe_load(text)

    assert set(document["jobs"]) == {"attributions", "test", "release"}
    release = document["jobs"]["release"]
    assert release["needs"] == ["test", "attributions"]
    assert [step["name"] for step in release["steps"]] == [
        "Checkout code",
        "Move the dev tag to this commit",
        "Publish release",
    ]
    publish = release["steps"][-1]
    assert "files" not in publish["with"]
    assert "Latest release from main branch" in publish["with"]["body"]
    assert "github-config-drift.tar.gz" not in text
    assert "actions/upload-artifact" not in text
    assert "actions/download-artifact" not in text


def test_ci_delegates_test_and_lint_to_make_after_docker_setup():
    root = Path(__file__).parent
    document = yaml.safe_load((root / ".github/workflows/test.yml").read_text())

    for name in ("test", "lint"):
        steps = document["jobs"][name]["steps"]
        assert [step["name"] for step in steps] == ["Checkout code", "Set up Docker", f"Run {name}"]
        assert steps[-1] == {"name": f"Run {name}", "run": f"make {name}"}
