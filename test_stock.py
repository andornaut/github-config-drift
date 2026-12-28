"""Verify filtered bind mounts and native command isolation without a Docker daemon."""

import os
import subprocess
from pathlib import Path

import pytest

LIBRARY = Path(__file__).parent / "tests/container/stock"
IMAGE = "sha256:" + "a" * 64


def git(project, *arguments):
    return subprocess.run(  # noqa: S603 Fixed Git fixture commands.
        [
            "/usr/bin/git",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(project),
            *arguments,
        ],
        check=True,
        capture_output=True,
        text=True,
    )


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    (root / "visible").write_text("public\n")
    (root / ".gitignore").write_text("private/\n")
    git(root, "init", "--quiet")
    git(root, "add", ".")
    git(
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "-qm",
        "Initial",
    )
    return root


def shell(env, script, *arguments):
    return subprocess.run(  # noqa: S603 Literal shell harness with fixture arguments.
        [
            "/bin/bash",
            "-eu",
            "-c",
            'source "$1"; ' + script,
            "bash",
            str(LIBRARY),
            *map(str, arguments),
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_public_copy_excludes_ignored_files_and_git_metadata(project, docker):
    env, _ = docker
    (project / "private").mkdir()
    (project / "private/ignored").write_text("not a check input")
    result = shell(
        env,
        'stock_begin "$2"; stock_run "$3" -- true; test -f "$stock_source/visible"; '
        'test ! -e "$stock_source/private"; test ! -e "$stock_source/.git"; stock_finish',
        project,
        IMAGE,
    )
    assert result.returncode == 0, result.stderr


def test_gitlink_directory_and_internal_symlink_are_preserved(project, docker):
    env, _ = docker
    (project / "ergogen/helper").mkdir(parents=True)
    (project / "untracked-empty").mkdir()
    git(
        project,
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{git(project, 'rev-parse', 'HEAD').stdout.strip()},ergogen/helper",
    )
    (project / "alias").symlink_to("ergogen/helper/", target_is_directory=True)
    result = shell(
        env,
        'stock_begin "$2"; stock_run "$3" -- true; test -d "$stock_source/ergogen/helper"; '
        'test -L "$stock_source/alias"; test ! -e "$stock_source/untracked-empty"; stock_finish',
        project,
        IMAGE,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture
def docker(tmp_path):
    binary = tmp_path / "bin"
    binary.mkdir()
    path = binary / "docker"
    path.write_text("""#!/bin/bash
set -e
printf '%s\\0' "$@" >> "$DOCKER_LOG"
case "$1" in
 image) printf 'sha256:%064d\\n' 0 ;;
 run)
  while (( $# )); do
   if [[ $1 == --cidfile ]]; then printf '%064d\\n' 0 > "$2"; break; fi
   shift
  done
  if [[ -n ${FAKE_OUTPUT:-} ]]; then
   stat -c 'mode during run: %a owner during run: %u:%g' "$FAKE_OUTPUT"
  fi
  printf 'native payload\\n'
  exit "${FAKE_RESULT:-0}"
  ;;
 rm) exit "${FAKE_CLEANUP:-0}" ;;
 ps) exit 0 ;;
esac
""")
    path.chmod(0o755)
    identity = binary / "id"
    identity.write_text("""#!/bin/bash
case "$1" in
 -u) printf '%s\\n' "${FAKE_UID:-19001}" ;;
 -g) printf '%s\\n' "${FAKE_GID:-19001}" ;;
 *) exit 2 ;;
esac
""")
    identity.chmod(0o755)
    log = tmp_path / "docker.args"
    log.touch()
    env = {
        **os.environ,
        "PATH": f"{binary}:{os.environ['PATH']}",
        "DOCKER_LOG": str(log),
        "FAKE_UID": "19001",
        "FAKE_GID": "19001",
    }
    env.pop("STOCK_OUTPUT_DIR", None)
    return env, log


@pytest.mark.parametrize("cpu_limit", [None, "2"], ids=["default", "two-cpu-runner"])
def test_native_argv_and_isolation_are_preserved(project, docker, cpu_limit):
    env, log = docker
    env.pop("CHECK_CPUS", None)
    if cpu_limit is not None:
        env["CHECK_CPUS"] = cpu_limit
    payload = "$(touch /scratch/must-not-run)"
    result = shell(
        env,
        'stock_begin "$2"; stock_run "$3" -- printf %s "$4"; stock_finish',
        project,
        IMAGE,
        payload,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "native payload\n"
    arguments = log.read_bytes().split(b"\0")
    for item in [
        b"--read-only",
        b"19001:19001",
        b"nofile=256:256",
        b"512",
        b"none",
        b"HOME=/tmp",
        payload.encode(),
    ]:
        assert item in arguments
    assert arguments[arguments.index(b"--cpus") + 1] == (cpu_limit or "4").encode()
    # The default 4g, in the bytes the helper passes after validating it.
    assert arguments[arguments.index(b"--memory") + 1] == str(4 * 1024**3).encode()
    assert any(b"target=/source,readonly" in item for item in arguments)
    assert not any(b"target=/outputs" in item for item in arguments)


def test_bridge_is_an_explicit_dependency_install_opt_in(project, docker):
    env, log = docker
    result = shell(
        env,
        'stock_begin "$2"; STOCK_NETWORK=bridge stock_run "$3" -- true; stock_finish',
        project,
        IMAGE,
    )
    assert result.returncode == 0, result.stderr
    assert b"bridge" in log.read_bytes().split(b"\0")


def test_custom_copy_image_needs_no_checkout_mount(project, docker):
    env, log = docker
    result = shell(
        env,
        'stock_begin "$2"; stock_run_image "$3" -- true; stock_finish',
        project,
        IMAGE,
    )
    assert result.returncode == 0, result.stderr
    assert b"target=/source" not in log.read_bytes()


def test_shellcheck_is_direct_and_always_offline(project, docker):
    env, log = docker
    result = shell(
        env,
        'stock_begin "$2"; STOCK_NETWORK=bridge stock_readonly "$3" /bin/shellcheck -x visible; stock_finish',
        project,
        IMAGE,
    )
    assert result.returncode == 0, result.stderr
    arguments = log.read_bytes().split(b"\0")
    assert b"/bin/shellcheck" in arguments
    assert b"/bin/sh" not in arguments
    assert b"none" in arguments
    assert any(b"target=/work,readonly" in item for item in arguments)


def test_explicit_output_directory_is_bound_writable(project, docker):
    env, log = docker
    result = shell(
        env,
        'stock_begin "$2"; mkdir "$scratch/project-output"; '
        'STOCK_OUTPUT_DIR=$scratch/project-output stock_run "$3" -- true; stock_finish',
        project,
        IMAGE,
    )
    assert result.returncode == 0, result.stderr
    assert b"target=/outputs" in log.read_bytes()


@pytest.mark.parametrize("status", ["0", "37"], ids=["passing", "failing"])
def test_output_uses_caller_ids_and_preserves_host_mode(project, docker, status):
    env, log = docker
    output = project.parent / "output"
    output.mkdir()
    output.chmod(0o750)
    env |= {
        "FAKE_UID": "23001",
        "FAKE_GID": "23002",
        "FAKE_OUTPUT": str(output),
        "FAKE_RESULT": status,
    }
    result = shell(
        env,
        'stock_begin "$2"; STOCK_OUTPUT_DIR=$4 stock_run "$3" -- true',
        project,
        IMAGE,
        output,
    )
    assert result.returncode == int(status), result.stderr
    assert "mode during run: 750" in result.stdout
    assert output.stat().st_mode & 0o7777 == 0o750
    arguments = log.read_bytes().split(b"\0")
    assert arguments[arguments.index(b"--user") + 1] == b"23001:23002"
    for path in (b"/work", b"/scratch", b"/tmp"):
        mount = next(item for item in arguments if item.startswith(path + b":"))
        assert b"uid=23001,gid=23002" in mount


def test_missing_output_is_created_by_the_caller_before_docker(project, docker):
    env, _ = docker
    output = project.parent / "missing-output"
    env |= {"FAKE_UID": "23001", "FAKE_GID": "23002", "FAKE_OUTPUT": str(output)}
    result = shell(
        env,
        'stock_begin "$2"; STOCK_OUTPUT_DIR=$4 stock_run "$3" -- true',
        project,
        IMAGE,
        output,
    )
    assert result.returncode == 0, result.stderr
    assert output.is_dir()
    stat = output.stat()
    assert (stat.st_uid, stat.st_gid) == (os.getuid(), os.getgid())
    assert f"owner during run: {os.getuid()}:{os.getgid()}" in result.stdout


def test_output_creation_failure_prevents_docker(project, docker):
    env, log = docker
    blocker = project.parent / "blocker"
    blocker.write_text("not a directory\n")
    output = blocker / "output"
    script = (
        'stock_begin "$2"; '
        'if STOCK_OUTPUT_DIR=$4 stock_run "$3" -- true; then status=0; else status=$?; fi; '
        'exit "$status"'
    )
    result = shell(env, script, project, IMAGE, output)
    assert result.returncode != 0
    assert log.read_bytes() == b""


def test_no_output_uses_fixed_ids(project, docker):
    env, log = docker
    env |= {"FAKE_UID": "0", "FAKE_GID": "0"}
    result = shell(env, 'stock_begin "$2"; stock_run "$3" -- true; stock_finish', project, IMAGE)
    assert result.returncode == 0, result.stderr
    arguments = log.read_bytes().split(b"\0")
    assert arguments[arguments.index(b"--user") + 1] == b"19001:19001"
    for path in (b"/work", b"/scratch", b"/tmp"):
        mount = next(item for item in arguments if item.startswith(path + b":"))
        assert b"uid=19001,gid=19001" in mount


@pytest.mark.parametrize(
    "invocation",
    [
        'stock_run "$3" -- true',
        'stock_run_image "$3" -- true',
        'stock_readonly "$3" /bin/true',
    ],
    ids=["run", "run-image", "readonly"],
)
def test_root_output_is_refused_before_source_output_or_docker(project, docker, invocation):
    env, log = docker
    output = project.parent / "output"
    source_copy = project.parent / "source-copy"
    env |= {"FAKE_UID": "0", "FAKE_GID": "0", "SOURCE_COPY_LOG": str(source_copy)}
    script = (
        'stock_begin "$2"; '
        'stock_copy_source() { printf "called\\n" >> "$SOURCE_COPY_LOG"; }; '
        "STOCK_OUTPUT_DIR=$4 " + invocation
    )
    result = shell(env, script, project, IMAGE, output)
    assert result.returncode == 2, result.stderr
    assert "STOCK_OUTPUT_DIR requires a nonroot caller; refusing UID 0." in result.stderr
    assert not output.exists()
    assert not source_copy.exists()
    assert log.read_bytes() == b""


def test_root_direct_container_is_refused_before_container_removal(project, docker):
    env, log = docker
    output = project.parent / "output"
    env |= {"FAKE_UID": "0", "FAKE_GID": "0"}
    script = (
        'stock_begin "$2"; '
        'printf "%064d\\n" 0 > "$cidfile"; '
        'if STOCK_OUTPUT_DIR=$4 _stock_container image "$3" /bin/true; then status=0; else status=$?; fi; '
        'rm -f -- "$cidfile"; '
        'exit "$status"'
    )
    result = shell(env, script, project, IMAGE, output)
    assert result.returncode == 2, result.stderr
    assert "STOCK_OUTPUT_DIR requires a nonroot caller; refusing UID 0." in result.stderr
    assert not output.exists()
    assert log.read_bytes() == b""


def test_root_output_is_refused_before_stock_begin_creates_scratch(project, docker, tmp_path):
    env, log = docker
    output = project.parent / "output"
    mktemp_call = project.parent / "mktemp-call"
    temporary = tmp_path / "temporary"
    temporary.mkdir()
    env |= {
        "FAKE_UID": "0",
        "FAKE_GID": "0",
        "MKTEMP_LOG": str(mktemp_call),
        "TMPDIR": str(temporary),
    }
    before = list(temporary.iterdir())
    assert before == []
    script = (
        'mktemp() { printf "called\\n" >> "$MKTEMP_LOG"; command mktemp "$@"; }; STOCK_OUTPUT_DIR=$3 stock_begin "$2"'
    )
    result = shell(env, script, project, output)
    assert result.returncode == 2, result.stderr
    assert "STOCK_OUTPUT_DIR requires a nonroot caller; refusing UID 0." in result.stderr
    assert list(temporary.iterdir()) == before
    assert not mktemp_call.exists()
    assert not output.exists()
    assert log.read_bytes() == b""


def test_native_failure_status_is_preserved(project, docker):
    env, _ = docker
    env["FAKE_RESULT"] = "37"
    result = shell(env, 'stock_begin "$2"; stock_run "$3" -- false', project, IMAGE)
    assert result.returncode == 37


def test_tracked_path_through_external_parent_is_not_copied(project):
    outside = project.parent / "outside-directory"
    outside.mkdir()
    (outside / "payload").write_text("outside public source")
    (project / "escape").symlink_to(outside, target_is_directory=True)
    (project / ".gitignore").write_text("private/\nescape\n")
    blob = git(project, "rev-parse", "HEAD:visible").stdout.strip()
    git(project, "update-index", "--add", "--cacheinfo", f"100644,{blob},escape/payload")
    result = shell(None, 'stock_begin "$2"; stock_copy_source', project)
    assert result.returncode != 0
    assert "Source path escapes checkout" in result.stderr


def test_special_source_file_is_rejected_before_copy_can_block(project):
    (project / "visible").unlink()
    os.mkfifo(project / "visible")
    result = shell(
        None,
        '''timeout --signal=TERM --kill-after=1 1 /bin/bash -eu -c \
'source "$1"; stock_begin "$2"; stock_copy_source' bash "$1" "$2"''',
        project,
    )
    assert result.returncode == 2, result.stderr
    assert "not a regular file" in result.stderr
