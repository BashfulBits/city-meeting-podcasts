"""Behavioural tests for scripts/ci/install_ffmpeg_libs.sh and compile_constraints.sh.

The scripts run on GitHub runners with sudo/apt; here every external command is a stub on
PATH (getent, dig, sudo, timeout, apt-get, dpkg-query) and the system files are redirected through
the script's test hooks, so nothing touches the developer machine.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci" / "install_ffmpeg_libs.sh"
PIN_FILE = ROOT / "constraints" / "ubuntu-noble-apt.txt"
COMPILE = ROOT / "scripts" / "compile_constraints.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash required")


def _stub(path: Path, body: str) -> None:
    path.write_text("#!/usr/bin/env bash\n" + body)
    path.chmod(0o755)


def _pins() -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in PIN_FILE.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            name, version = line.split("=", 1)
            pins[name] = version
    return pins


def _stub_linux_target(bin_dir: Path) -> None:
    """compile_constraints.sh refuses to compile outside linux/amd64 (the audio-runner target).

    Stub ``uname`` so the compile-constraints tests keep exercising the timeout/retry logic on a
    macOS or arm64 developer machine instead of failing at that gate before reaching it.
    """
    _stub(
        bin_dir / "uname",
        'case "${1:-}" in\n  -s) echo Linux ;;\n  -m) echo x86_64 ;;\n  *) echo Linux ;;\nesac\n',
    )


@pytest.fixture
def env(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "calls.log"
    unresolvable = tmp_path / "unresolvable.txt"
    unresolvable.write_text("")
    installed = tmp_path / "installed.txt"
    installed.write_text("")
    # getent fails for every host listed in unresolvable.txt.
    sources = tmp_path / "sources.list.d"
    sources.mkdir()
    _stub(
        bin_dir / "getent",
        f'grep -qx -- "$2" "{unresolvable}" && exit 2\necho "1.2.3.4 $2"\n',
    )
    _stub(bin_dir / "dig", 'echo "9.9.9.9"\n')
    _stub(bin_dir / "sudo", 'exec "$@"\n')
    _stub(bin_dir / "timeout", 'shift\nexec "$@"\n')
    _stub(bin_dir / "apt-get", f'echo "apt-get $*" >> "{log}"\n')
    _stub(
        bin_dir / "dpkg-query",
        f'for a in "$@"; do pkg="$a"; done\n'
        f'grep -qx -- "$pkg" "{installed}" && {{ printf "install ok installed"; exit 0; }}\n'
        "exit 1\n",
    )
    mirrors = tmp_path / "apt-mirrors.txt"
    mirrors.write_text(
        "http://azure.archive.ubuntu.com/ubuntu/\nhttp://archive.ubuntu.com/ubuntu/\n"
    )
    hosts = tmp_path / "hosts"
    hosts.write_text("127.0.0.1 localhost\n")
    environ = dict(os.environ)
    environ.update(
        PATH=f"{bin_dir}:{environ['PATH']}",
        FFMPEG_LIBS_MIRRORS_FILE=str(mirrors),
        FFMPEG_LIBS_HOSTS_FILE=str(hosts),
        FFMPEG_LIBS_APT_SOURCES_DIR=str(sources),
    )
    return {
        "env": environ,
        "log": log,
        "mirrors": mirrors,
        "hosts": hosts,
        "installed": installed,
        "unresolvable": unresolvable,
        "bin": bin_dir,
        "sources": sources,
    }


def _run(env, *args):
    return subprocess.run(
        ["bash", str(SCRIPT), *args], env=env["env"], capture_output=True, text=True, timeout=30
    )


def test_requires_at_least_one_package(env):
    result = _run(env)
    assert result.returncode == 1
    assert "requires at least one apt package name" in result.stderr


def test_skips_apt_when_all_requested_packages_are_present(env):
    env["installed"].write_text("poppler-utils\ntesseract-ocr\n")
    result = _run(env, "poppler-utils", "tesseract-ocr")
    assert result.returncode == 0, result.stderr
    assert "skipping apt" in result.stdout
    assert not env["log"].exists()


def test_installs_missing_packages_with_pinned_versions(env):
    pins = _pins()
    result = _run(env, "poppler-utils", "tesseract-ocr")
    assert result.returncode == 0, result.stderr
    calls = env["log"].read_text().splitlines()
    assert len(calls) == 2 and calls[0].endswith("update")
    assert (
        f"install -y -qq --no-install-recommends "
        f"poppler-utils={pins['poppler-utils']} tesseract-ocr={pins['tesseract-ocr']}"
    ) in calls[1]
    assert "Acquire::Retries=2" in calls[0]
    # The healthy mirror list is left exactly as it was (both mirrors, in order).
    assert env["mirrors"].read_text() == (
        "http://azure.archive.ubuntu.com/ubuntu/\nhttp://archive.ubuntu.com/ubuntu/\n"
    )
    assert env["hosts"].read_text() == "127.0.0.1 localhost\n"


def test_only_missing_packages_are_installed(env):
    pins = _pins()
    env["installed"].write_text("poppler-utils\n")
    result = _run(env, "poppler-utils", "tesseract-ocr")
    assert result.returncode == 0, result.stderr
    install = env["log"].read_text().splitlines()[-1]
    assert f"tesseract-ocr={pins['tesseract-ocr']}" in install
    assert "poppler-utils" not in install


def test_unpinned_package_fails_closed_before_apt(env):
    result = _run(env, "curl")
    assert result.returncode != 0
    assert "no pinned apt version for 'curl'" in result.stderr
    assert not env["log"].exists()


def test_drops_unresolvable_azure_mirror_only(env):
    env["unresolvable"].write_text("azure.archive.ubuntu.com\n")
    result = _run(env, "poppler-utils")
    assert result.returncode == 0, result.stderr
    assert env["mirrors"].read_text() == "http://archive.ubuntu.com/ubuntu/\n"
    assert "::warning::azure.archive.ubuntu.com does not resolve" in result.stdout


def test_pins_archive_hosts_via_public_resolver_when_runner_cannot_resolve(env):
    env["unresolvable"].write_text("archive.ubuntu.com\nsecurity.ubuntu.com\n")
    result = _run(env, "poppler-utils")
    assert result.returncode == 0, result.stderr
    hosts = env["hosts"].read_text()
    assert "9.9.9.9 archive.ubuntu.com" in hosts
    assert "9.9.9.9 security.ubuntu.com" in hosts


def test_disables_broken_microsoft_source(env):
    microsoft = env["sources"] / "microsoft-prod.list"
    microsoft_source = (
        "deb [arch=amd64] https://packages.microsoft.com/ubuntu/24.04/prod noble main\n"
    )
    microsoft.write_text(microsoft_source)
    ubuntu = env["sources"] / "ubuntu.sources"
    ubuntu.write_text("URIs: http://archive.ubuntu.com/ubuntu/\n")
    result = _run(env, "poppler-utils")
    assert result.returncode == 0, result.stderr
    assert not microsoft.exists()
    disabled = env["sources"] / "microsoft-prod.list.disabled"
    assert disabled.exists() and disabled.read_text() == microsoft_source
    assert ubuntu.exists()
    assert "::notice::disabling apt source microsoft-prod.list" in result.stderr
    calls = env["log"].read_text().splitlines()
    assert calls[0].endswith("update") and "install" in calls[1]


def test_apt_failure_prints_diagnostics_and_fails(env):
    _stub(env["bin"] / "apt-get", "exit 100\n")
    result = _run(env, "poppler-utils")
    assert result.returncode == 1
    assert "::error::apt could not install the requested packages" in result.stderr
    assert "http://archive.ubuntu.com/ubuntu/" in result.stdout


def test_a_failed_update_is_retried_once_without_the_azure_mirror(env):
    first = env["bin"].parent / "updated-once"
    _stub(
        env["bin"] / "apt-get",
        f'echo "apt-get $*" >> "{env["log"]}"\n'
        f'if [[ "${{@: -1}}" == update && ! -e "{first}" ]]; then touch "{first}"; exit 124; fi\n',
    )
    result = _run(env, "poppler-utils")
    assert result.returncode == 0, result.stderr
    calls = env["log"].read_text().splitlines()
    assert [("install" in call) for call in calls] == [False, False, True]
    assert env["mirrors"].read_text() == "http://archive.ubuntu.com/ubuntu/\n"


def test_apt_pinned_helper_resolves_manifest_and_fails_closed():
    helper = ROOT / "scripts" / "ci" / "apt_pinned.sh"
    pins = _pins()
    result = subprocess.run(
        ["bash", str(helper), "poppler-utils", "tesseract-ocr"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == [
        f"poppler-utils={pins['poppler-utils']}",
        f"tesseract-ocr={pins['tesseract-ocr']}",
    ]
    missing = subprocess.run(
        ["bash", str(helper), "curl"], capture_output=True, text=True, timeout=30
    )
    assert missing.returncode == 1
    assert "no pinned apt version for 'curl'" in missing.stderr
    empty = subprocess.run(["bash", str(helper)], capture_output=True, text=True, timeout=30)
    assert empty.returncode == 1
    assert "needs at least one package name" in empty.stderr


def test_ffmpeg_pin_helper_is_the_single_source():
    pin_text = (ROOT / "constraints" / "ffmpeg.env").read_text()
    values = {}
    for line in pin_text.splitlines():
        line = line.split("#", 1)[0].strip()
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    script = (
        ". scripts/ci/ffmpeg_pin.sh\n"
        'printf "%s\\n%s\\n%s\\n%s\\n" "$FFMPEG_VERSION" "$FFMPEG_BUNDLE_VERSION" '
        '"$FFMPEG_SHA256" "$FFMPEG_URL"\n'
    )
    environ = dict(os.environ, B2_PUBLIC_BASE_URL="https://cdn.example")
    result = subprocess.run(
        ["bash", "-c", script], cwd=ROOT, env=environ, capture_output=True, text=True, timeout=30
    )
    assert result.returncode == 0, result.stderr
    version = values["FFMPEG_VERSION"]
    bundle = values.get("FFMPEG_BUNDLE_VERSION") or version
    assert result.stdout.splitlines() == [
        version,
        bundle,
        values["FFMPEG_SHA256"],
        f"https://cdn.example/deps/ffmpeg/{bundle}/ffmpeg-{bundle}-linux64-static-bundled.tar.xz",
    ]
    environ.pop("B2_PUBLIC_BASE_URL")
    missing = subprocess.run(
        ["bash", "-c", script], cwd=ROOT, env=environ, capture_output=True, text=True, timeout=30
    )
    assert missing.returncode != 0
    assert "B2_PUBLIC_BASE_URL must be set" in missing.stderr


def test_compile_constraints_timeout_is_a_failure_not_a_skip(tmp_path):
    """A pip-compile that hangs is killed, retried once, and then fails the script: pip-compile
    only writes output on success, so reporting success here would pass the drift diff."""
    if shutil.which("timeout") is None and shutil.which("gtimeout") is None:
        pytest.skip("GNU timeout required")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    runner = shutil.which("timeout") or shutil.which("gtimeout")
    _stub(bin_dir / "timeout", f'exec "{runner}" "$@"\n')
    _stub_linux_target(bin_dir)
    _stub(bin_dir / "python", "exit 0\n")
    _stub(bin_dir / "pip-compile", "sleep 30\n")
    work = tmp_path / "repo"
    (work / "scripts").mkdir(parents=True)
    shutil.copy(COMPILE, work / "scripts" / "compile_constraints.sh")
    environ = dict(os.environ)
    environ.update(PATH=f"{bin_dir}:{environ['PATH']}", IN_CONTAINER="1", LANE_TIMEOUT="1")
    result = subprocess.run(
        ["bash", str(work / "scripts" / "compile_constraints.sh")],
        cwd=work,
        env=environ,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1
    assert "retrying prod once" in result.stdout
    assert "timed out twice" in result.stderr
    assert "compiling constraints/asr.txt" not in result.stdout


def test_compile_constraints_real_resolution_failure_is_not_retried(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _stub(bin_dir / "timeout", 'shift 2\nexec "$@"\n')
    _stub_linux_target(bin_dir)
    _stub(bin_dir / "python", "exit 0\n")
    _stub(bin_dir / "pip-compile", 'echo "No matching distribution"; exit 2\n')
    work = tmp_path / "repo"
    (work / "scripts").mkdir(parents=True)
    shutil.copy(COMPILE, work / "scripts" / "compile_constraints.sh")
    environ = dict(os.environ)
    environ.update(PATH=f"{bin_dir}:{environ['PATH']}", IN_CONTAINER="1")
    result = subprocess.run(
        ["bash", str(work / "scripts" / "compile_constraints.sh")],
        cwd=work,
        env=environ,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 1
    assert "retrying" not in result.stdout
    assert "No matching distribution" in result.stdout
    assert "pip-compile failed for constraints/prod.txt (exit 2)" in result.stderr
