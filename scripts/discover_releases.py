#!/usr/bin/env python3
"""Discover upstream llvm/llvm-project releases and emit missing platform matrix entries."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

UPSTREAM_REPO_DEFAULT = "llvm/llvm-project"
TARGET_REPO_DEFAULT = "brychanrobot/llvm-clang-slim"
STABLE_TAG_RE = re.compile(r"^llvmorg-(\d+\.\d+\.\d+)$")
API_BASE = "https://api.github.com"


@dataclass(frozen=True)
class PlatformSpec:
    platform: str
    runner: str
    archive_format: str
    native_smoke_test: bool

    def output_asset(self, version: str) -> str:
        return f"llvm-clang-slim-{version}-{self.platform}.{self.archive_format}"


def default_platform_specs(windows_arm_runner: str = "windows-11-arm") -> list[PlatformSpec]:
    return [
        PlatformSpec("linux-x86_64", "ubuntu-latest", "tar.zst", True),
        PlatformSpec("linux-aarch64", "ubuntu-24.04-arm", "tar.zst", True),
        PlatformSpec("macos-aarch64", "macos-latest", "tar.zst", True),
        PlatformSpec("windows-x86_64", "windows-latest", "zip", True),
        PlatformSpec(
            "windows-aarch64",
            windows_arm_runner,
            "zip",
            windows_arm_runner.startswith("windows"),
        ),
    ]


def extract_stable_version(release: dict[str, Any]) -> str | None:
    """Return 'X.Y.Z' for a stable upstream llvmorg-X.Y.Z release, else None."""
    if release.get("draft") or release.get("prerelease"):
        return None
    tag = release.get("tag_name") or ""
    match = STABLE_TAG_RE.match(tag)
    if not match:
        return None
    return match.group(1)


def _exact_candidates(platform: str, version: str) -> list[str]:
    if platform == "linux-x86_64":
        return [
            f"LLVM-{version}-Linux-X64.tar.zst",
            f"LLVM-{version}-Linux-X64.tar.xz",
        ]
    if platform == "linux-aarch64":
        return [
            f"LLVM-{version}-Linux-ARM64.tar.zst",
            f"LLVM-{version}-Linux-ARM64.tar.xz",
        ]
    if platform == "macos-aarch64":
        return [
            f"LLVM-{version}-macOS-ARM64.tar.zst",
            f"LLVM-{version}-macOS-ARM64.tar.xz",
        ]
    if platform == "windows-x86_64":
        return [
            f"clang+llvm-{version}-x86_64-pc-windows-msvc.tar.zst",
            f"clang+llvm-{version}-x86_64-pc-windows-msvc.tar.xz",
        ]
    if platform == "windows-aarch64":
        return [
            f"clang+llvm-{version}-aarch64-pc-windows-msvc.tar.zst",
            f"clang+llvm-{version}-aarch64-pc-windows-msvc.tar.xz",
        ]
    raise ValueError(f"Unsupported platform: {platform}")


def select_upstream_asset(
    platform: str,
    version: str,
    assets: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Select the preferred upstream binary archive for a platform, preferring .tar.zst."""
    by_name = {a["name"]: a for a in assets if isinstance(a.get("name"), str)}
    for candidate in _exact_candidates(platform, version):
        if candidate in by_name:
            return by_name[candidate]

    if platform == "macos-aarch64":
        fallback_re = re.compile(
            rf"^clang\+llvm-{re.escape(version)}-arm64-apple-darwin[^/]*\.tar\.(zst|xz)$"
        )
        matches = [a for name, a in by_name.items() if fallback_re.match(name)]
        if matches:
            matches.sort(key=lambda a: (0 if a["name"].endswith(".tar.zst") else 1, a["name"]))
            return matches[0]

    return None


def build_matrix_entries(
    release: dict[str, Any],
    existing_assets: set[str],
    *,
    force: bool = False,
    platform_specs: list[PlatformSpec] | None = None,
    platforms_filter: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Build matrix entries for all missing (or forced) platforms available on a release."""
    version = extract_stable_version(release)
    if not version:
        return []

    specs = platform_specs if platform_specs is not None else default_platform_specs()
    assets = release.get("assets") or []
    by_name = {a["name"]: a for a in assets if isinstance(a.get("name"), str)}
    entries: list[dict[str, Any]] = []

    for spec in specs:
        if platforms_filter and spec.platform not in platforms_filter:
            continue
        upstream = select_upstream_asset(spec.platform, version, assets)
        if upstream is None:
            continue
        output_asset = spec.output_asset(version)
        if not force and output_asset in existing_assets:
            continue
        attestation = by_name.get(f"{upstream['name']}.jsonl")
        entries.append(
            {
                "version": version,
                "platform": spec.platform,
                "runner": spec.runner,
                "upstream_asset": upstream["name"],
                "upstream_url": upstream["browser_download_url"],
                "upstream_digest": upstream.get("digest") or "",
                "attestation_url": (
                    attestation["browser_download_url"] if attestation else ""
                ),
                "output_asset": output_asset,
                "archive_format": spec.archive_format,
                "native_smoke_test": spec.native_smoke_test,
            }
        )

    return entries


def _github_get_json(url: str, token: str | None = None) -> Any | None:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "llvm-clang-slim-sync",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"GitHub API error {exc.code} for {url}: {body}") from exc


def fetch_existing_assets(target_repo: str, version: str, token: str | None) -> set[str]:
    url = f"{API_BASE}/repos/{target_repo}/releases/tags/{version}"
    data = _github_get_json(url, token)
    if not data:
        return set()
    return {
        a["name"]
        for a in (data.get("assets") or [])
        if isinstance(a.get("name"), str)
    }


def fetch_upstream_releases(
    upstream_repo: str,
    *,
    version: str | None,
    limit: int,
    token: str | None,
) -> list[dict[str, Any]]:
    if version:
        clean_version = version.removeprefix("llvmorg-")
        url = f"{API_BASE}/repos/{upstream_repo}/releases/tags/llvmorg-{clean_version}"
        rel = _github_get_json(url, token)
        if rel is None:
            raise RuntimeError(f"Upstream release llvmorg-{clean_version} not found in {upstream_repo}")
        if extract_stable_version(rel) is None:
            raise RuntimeError(
                f"Upstream release llvmorg-{clean_version} is not a stable non-draft release"
            )
        return [rel]

    url = f"{API_BASE}/repos/{upstream_repo}/releases?per_page=30"
    releases = _github_get_json(url, token) or []
    stable: list[dict[str, Any]] = []
    for rel in releases:
        if extract_stable_version(rel) is not None:
            stable.append(rel)
            if len(stable) >= limit:
                break
    return stable


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream-repo", default=UPSTREAM_REPO_DEFAULT)
    parser.add_argument("--target-repo", default=TARGET_REPO_DEFAULT)
    parser.add_argument("--version", default="", help="Specific LLVM version X.Y.Z to sync")
    parser.add_argument(
        "--limit",
        type=int,
        default=3,
        help="Number of latest stable upstream releases to inspect in default mode",
    )
    parser.add_argument("--force", action="store_true", help="Rebuild assets even if already published")
    parser.add_argument(
        "--platforms",
        default="",
        help="Optional comma-separated platform filter",
    )
    parser.add_argument(
        "--windows-arm-runner",
        default="windows-11-arm",
        help="Runner label to use for windows-aarch64",
    )
    parser.add_argument("--github-output", default="", help="Optional path to $GITHUB_OUTPUT")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or None
    platforms_filter = (
        {p.strip() for p in args.platforms.split(",") if p.strip()}
        if args.platforms.strip()
        else None
    )
    specs = default_platform_specs(windows_arm_runner=args.windows_arm_runner)

    releases = fetch_upstream_releases(
        args.upstream_repo,
        version=args.version.strip() or None,
        limit=args.limit,
        token=token,
    )

    matrix: list[dict[str, Any]] = []
    for rel in releases:
        ver = extract_stable_version(rel)
        assert ver is not None
        existing = set() if args.force else fetch_existing_assets(args.target_repo, ver, token)
        matrix.extend(
            build_matrix_entries(
                rel,
                existing,
                force=args.force,
                platform_specs=specs,
                platforms_filter=platforms_filter,
            )
        )

    matrix_json = json.dumps(matrix, separators=(",", ":"))
    if args.github_output:
        with open(args.github_output, "a", encoding="utf-8") as fh:
            fh.write(f"matrix={matrix_json}\n")
            fh.write(f"has_work={'true' if matrix else 'false'}\n")
    print(json.dumps(matrix, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
