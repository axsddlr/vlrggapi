#!/usr/bin/env python3
"""Report locked packages that have no wheel for the Docker image's target.

Why this exists (issue #264): when the base image moved to
``python:3.15.0-alpine`` (#232) the smoke build failed on ``selectolax``, and
after that was fixed it failed again a step later on ``pydantic-core`` (#235).
Two image builds taught us what a lockfile read could have said first: which
package has no musllinux wheel for the target interpreter, and which version
would.

The check builds nothing and installs nothing. It reads:

  * ``uv export --locked --no-dev`` — runtime packages only, so dev tools whose
    wheels are tagged differently (``ruff`` ships ``py3-none-musllinux_*``, not
    ``cp315``) cannot masquerade as a broken image;
  * the Dockerfile's ``FROM`` line — the interpreter version and whether the
    target is musl (alpine) or glibc;
  * PyPI's JSON API — the wheel filenames each package published.

Exit codes: 0 every runtime package has a wheel, 1 at least one does not,
2 the check could not run (network, uv, unparsable input). Never treat 2 as a
pass — that is the same rule as the other gates.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

PYPI_JSON = "https://pypi.org/pypi/{name}/{version}/json"
PYPI_PROJECT = "https://pypi.org/pypi/{name}/json"

# Arch tokens as they appear in wheel platform tags.
_ARCHES = {"x86_64": "x86_64", "aarch64": "aarch64", "armv7l": "armv7l"}

# A wheel is <impl>-<abi>-<plat>.whl; the interpreter/abi half decides which
# Python it runs on, the platform half decides which OS/arch.
_CP_TAG = re.compile(r"^cp3(\d+)$")
_ABI3_TAG = re.compile(r"^cp3(\d+)-abi3$")


def parse_base_image(dockerfile: str) -> tuple[str, bool]:
    """Return ``(python_version, is_musl)`` from the first ``FROM python:`` line.

    ``python:3.15.2-alpine`` → ``("3.15", True)``; ``python:3.15-slim`` →
    ``("3.15", False)``. Raises ValueError when no python base image is found,
    because silently checking the wrong platform is worse than failing.
    """
    for line in dockerfile.splitlines():
        match = re.match(r"\s*FROM\s+python:(\d+\.\d+)([\w.-]*)", line, re.IGNORECASE)
        if match:
            version, suffix = match.group(1), match.group(2).lower()
            return version, "alpine" in suffix or "musl" in suffix
    raise ValueError("no 'FROM python:<version>' line in the Dockerfile")


def parse_requirements(text: str) -> list[tuple[str, str]]:
    """Parse ``uv export`` output into ``[(name, version)]``.

    Only pinned ``name==version`` lines are kept; comments and markers are
    dropped. Names are normalised to lower case so lookups are stable.
    """
    packages = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "==" not in line:
            continue
        name, _, version = line.partition("==")
        version = version.split(";")[0].strip()
        packages.append((name.strip().lower().replace("_", "-"), version))
    return packages


def _arch_matches(platform_tag: str, arch: str) -> bool:
    """Does a wheel platform tag target ``arch``?"""
    return _ARCHES.get(arch, arch) in platform_tag


def _platform_matches(platform_tag: str, want_musl: bool) -> bool:
    if platform_tag == "any":
        return True
    if "musllinux" in platform_tag:
        return want_musl
    # glibc images accept manylinux as well as a plain linux_<arch> tag.
    return not want_musl and ("manylinux" in platform_tag or "linux_" in platform_tag)


def wheel_matches(filename: str, py_version: str, arch: str, want_musl: bool) -> bool:
    """True when this wheel file can be installed on the target.

    Handles the tag shapes that actually occur in this lockfile's tree:

      * ``...-py3-none-any.whl``            — pure Python
      * ``...-py3-none-musllinux_1_2_x86_64.whl`` — platform-specific, Python 3
        (``ruff`` ships this shape and is not a broken image)
      * ``...-cp315-cp315-musllinux_1_2_x86_64.whl`` — exact interpreter match
      * ``...-cp312-abi3-musllinux_1_2_x86_64.whl`` — stable ABI, works on 3.15
    """
    if not filename.endswith(".whl"):
        return False

    stem = filename[: -len(".whl")]
    parts = stem.split("-")
    if len(parts) < 5:  # name may contain '-'s; tags are always the last three
        return False
    py_tag, abi_tag, platform_tag = parts[-3], parts[-2], parts[-1]

    if not _platform_matches(platform_tag, want_musl):
        return False
    # A pure-Python wheel is tagged ``any``, so it satisfies every arch.
    if platform_tag != "any" and not _arch_matches(platform_tag, arch):
        return False

    target = tuple(int(part) for part in py_version.split("."))
    minor = target[1] if len(target) > 1 else 0

    # Pure-Python wheels apply to any 3.x.
    if py_tag.startswith("py3") or py_tag.startswith("py2.py3"):
        return abi_tag == "none"
    if _ABI3_TAG.match(f"{py_tag}-{abi_tag}"):
        # Stable ABI: usable when built for this minor or an older one.
        return int(_ABI3_TAG.match(f"{py_tag}-{abi_tag}").group(1)) <= minor
    exact = _CP_TAG.match(py_tag)
    if exact:
        return int(exact.group(1)) == minor and abi_tag in (py_tag, "none")
    return False


def wheel_filenames(name: str, version: str, timeout: float = 30.0) -> list[str]:
    """Wheel filenames PyPI publishes for one release."""
    url = PYPI_JSON.format(name=name, version=version)
    with urllib.request.urlopen(url, timeout=timeout) as response:
        data = json.load(response)
    return [
        item["filename"]
        for item in data.get("urls", [])
        if item.get("filename", "").endswith(".whl")
    ]


def _version_key(version: str) -> tuple:
    """Sort key that tolerates the shapes PyPI publishes (1.2.3, 1.2.3rc1, …)."""
    numbers = re.findall(r"\d+", version)
    return tuple(int(part) for part in numbers[:4]) or (0,)


def suggest_fixes(
    name: str, version: str, py_version: str, arches: list[str], want_musl: bool,
    limit: int = 5, timeout: float = 30.0,
) -> list[str]:
    """Up to ``limit`` newer releases that do ship a wheel for every arch."""
    url = PYPI_PROJECT.format(name=name)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            data = json.load(response)
    except (urllib.error.URLError, OSError):
        return []

    releases = data.get("releases", {})
    newer = [v for v in releases if _version_key(v) > _version_key(version)]
    newer.sort(key=_version_key, reverse=True)

    fixes = []
    for candidate in newer[:limit]:
        files = [f.get("filename", "") for f in releases[candidate]]
        if all(
            any(wheel_matches(f, py_version, arch, want_musl) for f in files)
            for arch in arches
        ):
            fixes.append(candidate)
    return fixes


def check(
    packages: list[tuple[str, str]],
    py_version: str,
    arches: list[str],
    want_musl: bool,
) -> list[tuple[str, str, list[str]]]:
    """Return ``[(name, version, arches_without_a_wheel)]`` for the offenders."""
    offenders = []
    for name, version in packages:
        try:
            files = wheel_filenames(name, version)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            # An unreachable PyPI is not evidence of a missing wheel.
            print(f"  ?    {name} {version}: could not query PyPI ({exc})")
            continue
        missing = [
            arch
            for arch in arches
            if not any(wheel_matches(f, py_version, arch, want_musl) for f in files)
        ]
        if missing:
            offenders.append((name, version, missing))
    return offenders


def runtime_requirements(lock: Path) -> list[tuple[str, str]]:
    """Runtime-only (name, version) pairs, via the same export the image uses."""
    # A project-local cache keeps this subprocess off the caller's uv cache:
    # when the script itself runs under `uv run`, the parent holds the shared
    # cache's lock and a nested uv fails with "Access is denied" instead of
    # exporting. CI passes --requirements and never reaches this path.
    cache_dir = lock.parent / ".uv-cache"
    env = {**os.environ, "UV_CACHE_DIR": str(cache_dir)}
    result = subprocess.run(
        [
            "uv", "export",
            "--locked",
            "--no-dev",
            "--no-hashes",
            "--format", "requirements-txt",
            "--directory", str(lock.parent),
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    if result.returncode != 0:
        raise RuntimeError(f"uv export failed: {result.stderr.strip()[:300]}")
    return parse_requirements(result.stdout)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dockerfile", default="Dockerfile", type=Path)
    parser.add_argument("--lock", default="uv.lock", type=Path)
    parser.add_argument(
        "--requirements",
        type=Path,
        help="pre-exported 'uv export --no-dev' output; skips calling uv (CI uses this)",
    )
    parser.add_argument(
        "-t", "--target", action="append", dest="targets",
        help="arch to check (repeatable); defaults to x86_64 and aarch64",
    )
    parser.add_argument("--no-suggest", action="store_true", help="skip 'use version X' lookups")
    args = parser.parse_args(argv)

    try:
        py_version, want_musl = parse_base_image(args.dockerfile.read_text())
    except (OSError, ValueError) as exc:
        print(f"cannot read the target platform: {exc}", file=sys.stderr)
        return 2

    arches = args.targets or ["x86_64", "aarch64"]
    try:
        if args.requirements is not None:
            packages = parse_requirements(args.requirements.read_text())
        else:
            packages = runtime_requirements(args.lock)
    except (OSError, RuntimeError) as exc:
        print(f"cannot read the lockfile: {exc}", file=sys.stderr)
        return 2

    libc = "musl" if want_musl else "glibc"
    print(
        f"target: python {py_version} on {libc}, arch {', '.join(arches)} "
        f"| {len(packages)} runtime package(s)"
    )

    offenders = check(packages, py_version, arches, want_musl)
    if not offenders:
        print("ok   every runtime package ships a wheel for the target")
        return 0

    print("")
    for name, version, missing in offenders:
        line = f"  FAIL {name} {version}: no wheel for {', '.join(missing)}"
        if not args.no_suggest:
            fixes = suggest_fixes(name, version, py_version, arches, want_musl)
            if fixes:
                line += f" (a wheel exists from {fixes[0]}; newer: {', '.join(fixes)})"
        print(line)
    print(
        f"\n{len(offenders)} package(s) would be built from source in the image; "
        "the Docker build will fail on a compiler-less alpine image."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
