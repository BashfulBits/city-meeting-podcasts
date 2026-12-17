#!/usr/bin/env python3
"""Install a checksum-pinned static ffmpeg/ffprobe bundle.

Used both while building the audio-runner image and by the GitHub Actions host jobs. The archive
is treated as untrusted input: only the two expected executables, the bundled ``lib/`` shared
libraries, the FFmpeg license file, and optional ``licenses/`` notices are copied out, and the
SHA-256 must match before the archive is opened.
"""

from __future__ import annotations

import argparse
import re
import shutil
import stat
import sys
import tarfile
import tempfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._pinned_fetch import download as _download  # noqa: E402

_LIB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*\.so(?:\.[0-9]+)*$")
_LICENSE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*\.txt$")


def install(
    *,
    url: str,
    sha256: str,
    install_dir: Path,
    timeout_seconds: float = 300,
) -> None:
    expected = sha256.removeprefix("sha256:").lower()
    install_dir = install_dir.resolve()
    bin_dir = install_dir / "bin"
    lib_dir = install_dir / "lib"
    marker = install_dir / ".sha256"
    if marker.exists() and marker.read_text(encoding="utf-8").strip() == expected:
        required = [
            bin_dir / "ffmpeg",
            bin_dir / "ffprobe",
            install_dir / "LICENSE.ffmpeg.txt",
            install_dir / "SOURCE.txt",
        ]
        libs_present = lib_dir.is_dir() and any(lib_dir.iterdir())
        if all(path.is_file() for path in required) and libs_present:
            return

    with tempfile.TemporaryDirectory(prefix="citypods_ffmpeg_") as tmp:
        archive_path = Path(tmp) / "ffmpeg.tar.xz"
        actual = _download(url, archive_path, timeout_seconds=timeout_seconds)
        if actual != expected:
            raise RuntimeError(
                f"ffmpeg archive checksum mismatch: expected {expected}, downloaded {actual}"
            )

        found: dict[str, tarfile.TarInfo] = {}
        found_libs: dict[str, tarfile.TarInfo] = {}
        found_licenses: dict[str, tarfile.TarInfo] = {}
        license_member: tarfile.TarInfo | None = None
        with tarfile.open(archive_path, mode="r:xz") as archive:
            for member in archive.getmembers():
                if not member.isfile():
                    continue
                parts = Path(member.name).parts
                name = parts[-1] if parts else ""
                if name in {"ffmpeg", "ffprobe"}:
                    found.setdefault(name, member)
                elif name == "LICENSE.txt":
                    license_member = member
                elif len(parts) >= 2 and parts[-2] == "lib" and _LIB_NAME_RE.match(name):
                    found_libs.setdefault(name, member)
                elif len(parts) >= 2 and parts[-2] == "licenses" and _LICENSE_NAME_RE.match(name):
                    found_licenses.setdefault(name, member)
            missing = {"ffmpeg", "ffprobe"} - found.keys()
            if missing:
                raise RuntimeError(f"ffmpeg archive missing executable(s): {sorted(missing)}")
            if license_member is None:
                raise RuntimeError("ffmpeg archive missing LICENSE.txt")
            if not found_libs:
                raise RuntimeError("ffmpeg archive missing bundled runtime libraries (lib/)")

            staged = Path(tmp) / "bin"
            staged.mkdir()
            for name, member in found.items():
                source = archive.extractfile(member)
                if source is None:
                    raise RuntimeError(f"could not read {name} from ffmpeg archive")
                target = staged / name
                with source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            staged_libs = Path(tmp) / "lib"
            staged_libs.mkdir()
            for name, member in found_libs.items():
                source = archive.extractfile(member)
                if source is None:
                    raise RuntimeError(f"could not read lib/{name} from ffmpeg archive")
                target = staged_libs / name
                with source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)
                target.chmod(0o644)
            staged_licenses = Path(tmp) / "licenses"
            for name, member in found_licenses.items():
                staged_licenses.mkdir(exist_ok=True)
                source = archive.extractfile(member)
                if source is None:
                    raise RuntimeError(f"could not read licenses/{name} from ffmpeg archive")
                with source, (staged_licenses / name).open("wb") as output:
                    shutil.copyfileobj(source, output)
            license_source = archive.extractfile(license_member)
            if license_source is None:
                raise RuntimeError("could not read LICENSE.txt from ffmpeg archive")
            with license_source, (Path(tmp) / "LICENSE.ffmpeg.txt").open("wb") as output:
                shutil.copyfileobj(license_source, output)

        if install_dir.exists():
            shutil.rmtree(install_dir)
        install_dir.mkdir(parents=True)
        shutil.move(str(staged), str(bin_dir))
        shutil.move(str(staged_libs), str(lib_dir))
        if staged_licenses.is_dir():
            shutil.move(str(staged_licenses), str(install_dir / "licenses"))
        shutil.move(str(Path(tmp) / "LICENSE.ffmpeg.txt"), install_dir / "LICENSE.ffmpeg.txt")
        (install_dir / "SOURCE.txt").write_text(
            f"{url}\nsha256:{expected}\n",
            encoding="utf-8",
        )
        marker.write_text(expected + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--install-dir", type=Path, required=True)
    parser.add_argument("--timeout-seconds", type=float, default=300)
    args = parser.parse_args()
    install(
        url=args.url,
        sha256=args.sha256,
        install_dir=args.install_dir,
        timeout_seconds=args.timeout_seconds,
    )


if __name__ == "__main__":
    main()
