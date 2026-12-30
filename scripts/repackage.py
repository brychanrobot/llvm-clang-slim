#!/usr/bin/env python3
"""Download, verify, prune, and repackage an upstream LLVM/Clang release binary archive."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

KEPT_BIN_NAMES = frozenset(
    {
        "clang",
        "clang++",
        "clang-cl",
        "clang-cpp",
        "clang-tidy",
        "clang-format",
        "clangd",
        "lld",
        "ld.lld",
        "lld-link",
        "ld64.lld",
        "wasm-ld",
        "llvm-ar",
        "llvm-ranlib",
        "llvm-lib",
        "llvm-dlltool",
        "llvm-nm",
        "llvm-objcopy",
        "llvm-objdump",
        "llvm-readobj",
        "llvm-readelf",
        "llvm-symbolizer",
        "llvm-addr2line",
        "llvm-cov",
        "llvm-profdata",
        "llvm-strip",
    }
)

VERSIONED_CLANG_RE = re.compile(r"^clang-\d+(?:\.\d+)?$")

EXCLUDED_LIB_SUBDIRS = frozenset(
    {
        "cmake",
        "libear",
        "libscanbuild",
        "objects-RELEASE",
        "guile",
        "ocaml",
    }
)

EXCLUDED_INCLUDE_SUBDIRS = frozenset(
    {
        "llvm",
        "llvm-c",
        "clang",
        "clang-c",
        "clang-tidy",
        "mlir",
        "mlir-c",
        "flang",
        "flang-rt",
        "lldb",
        "lld",
        "polly",
        "bolt",
    }
)

KEPT_SHARE_SUBDIRS = frozenset({"libc++", "licenses"})

ALWAYS_KEEP_LIB_PREFIXES = ("libc++", "libunwind", "libomp", "libarcher")

EXCLUDED_SHARED_LIB_PREFIXES = (
    "liblldb",
    "libmlir",
    "libflang",
    "llvmpolly",
    "libremarks",
    "libfir",
    "libfortran",
    "libbolt",
)

EXCLUDED_WIN_DLL_PREFIXES = (
    "lldb",
    "liblldb",
    "mlir",
    "libmlir",
    "flang",
    "libflang",
    "polly",
)

MACHO_MAGICS = {
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
}

PRUNED_SUMMARY = [
    "flang / Fortran compiler, libraries, and headers (flang*, fir*, bbc, tco, lib/clang/*/finclude, libflang_rt*)",
    "MLIR tools, libraries, and headers (mlir*, include/mlir*)",
    "LLDB debugger, libraries, Python bindings, and headers (lldb*, liblldb*, lib/python*, include/lldb*)",
    "BOLT, Polly, opt, llc, lli, tblgen, doxygen/extra Clang refactoring tools (clang-repl, clang-check, clang-doc, etc.)",
    "Compiler-developer static libraries and CMake configs (lib/*.a, lib/*.lib, lib/cmake/, lib/*/cmake/)",
    "Compiler-developer headers (include/llvm*, include/clang*, include/lld*, include/polly*)",
    "Unused shared libraries not required by kept binaries (e.g. libclang.so, libclang-cpp.so, libLTO.so when unreferenced)",
    "Documentation, scan-build/view, opt-viewer, gdb scripts, and libexec/ analyzers",
]

KEPT_SUMMARY = [
    "Compilers & driver symlinks: clang, clang++, clang-cl, clang-cpp, clang-<major>",
    "Linting, formatting & LSP: clang-tidy, clang-format, clangd",
    "Linkers: lld, ld.lld, lld-link, ld64.lld, wasm-ld",
    "Binary utilities: llvm-ar, llvm-ranlib, llvm-lib, llvm-dlltool, llvm-nm, llvm-objcopy, llvm-objdump, llvm-readobj, llvm-readelf, llvm-symbolizer, llvm-addr2line, llvm-cov, llvm-profdata, llvm-strip",
    "Clang resource dir: lib/clang/ (builtin headers, compiler-rt ASan/UBSan/TSan/MSan/libFuzzer/profile runtimes, sanitizer share configs; excluding Fortran finclude/libflang_rt*)",
    "Required runtime shared libraries (.so/.dylib/.dll) referenced by kept binaries",
    "libc++, libc++abi, libunwind, and libomp headers/libraries/C++ modules where present",
    "Licensing & provenance: LICENSE.TXT, upstream NOTICE*/share/licenses/, PRUNED_FROM.txt",
]


def normalize_relpath(raw_path: str) -> str:
    """Strip leading ./ and top-level directory segment from a tar member path."""
    cleaned = raw_path.replace("\\", "/").lstrip("/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if "/" not in cleaned:
        return ""
    _, rest = cleaned.split("/", 1)
    return rest.rstrip("/")


def _is_license_name(name: str) -> bool:
    low = name.lower()
    return low.startswith(("license", "notice", "copying"))


def should_keep_relpath(rel_path: str) -> bool:
    """Return True if a path relative to the LLVM archive root should be kept."""
    if not rel_path:
        return False
    parts = rel_path.split("/")
    top = parts[0]

    # Root license/notice files.
    if len(parts) == 1:
        return _is_license_name(top)

    if top == "bin":
        if len(parts) != 2:
            return False
        name = parts[1]
        low = name.lower()
        if low.endswith(".dll"):
            return not low.startswith(EXCLUDED_WIN_DLL_PREFIXES)
        stem = low.removesuffix(".exe")
        if stem in KEPT_BIN_NAMES:
            return True
        return bool(VERSIONED_CLANG_RE.match(stem))

    if top == "lib":
        if len(parts) == 1:
            return True
        second = parts[1]
        low_second = second.lower()

        if second == "clang":
            # Keep lib/clang/<ver>/{bin,include,lib,share}; prune Fortran artifacts.
            if len(parts) >= 4 and parts[3] == "finclude":
                return False
            if "libflang_rt" in parts[-1].lower():
                return False
            return True

        if second in EXCLUDED_LIB_SUBDIRS or second.startswith("python"):
            return False

        # Direct files under lib/.
        if len(parts) == 2:
            if low_second.startswith(ALWAYS_KEEP_LIB_PREFIXES):
                return True
            if low_second.endswith((".a", ".lib", ".pdb")):
                return False
            if low_second.startswith(EXCLUDED_SHARED_LIB_PREFIXES):
                return False
            # Keep remaining shared libs temporarily; unused ones are pruned via ldd/otool.
            return True

        # Subdirectories under lib/<triple>/ or lib/c++/, etc.
        if "cmake" in parts[2:]:
            return False
        leaf_low = parts[-1].lower()
        if leaf_low.startswith(EXCLUDED_SHARED_LIB_PREFIXES):
            return False
        return True

    if top == "include":
        second = parts[1]
        if second in EXCLUDED_INCLUDE_SUBDIRS:
            return False
        return True

    if top == "share":
        second = parts[1]
        if second in KEPT_SHARE_SUBDIRS:
            return True
        return _is_license_name(parts[-1])

    # Exclude libexec/, man/, docs/, etc.
    return False


def download_file(url: str, dest: Path) -> None:
    print(f"Downloading {url} -> {dest}", flush=True)
    headers = {"User-Agent": "llvm-clang-slim-sync"}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and "github.com" in url:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(req, timeout=300) as resp, dest.open("wb") as fh:
        shutil.copyfileobj(resp, fh, length=4 * 1024 * 1024)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_sha256(path: Path, expected_digest: str) -> str:
    actual = sha256_file(path)
    if expected_digest:
        norm = expected_digest.strip().removeprefix("sha256:").lower()
        if actual != norm:
            raise RuntimeError(
                f"SHA-256 mismatch for {path.name}: expected {norm}, got {actual}"
            )
        print(f"Verified SHA-256: {actual}", flush=True)
    else:
        print(f"Computed SHA-256 (no API digest provided): {actual}", flush=True)
    return actual


def verify_attestation(
    archive: Path,
    bundle: Path,
    upstream_repo: str,
) -> str:
    cmd = [
        "gh",
        "attestation",
        "verify",
        str(archive),
        "--repo",
        upstream_repo,
        "--bundle",
        str(bundle),
    ]
    print(f"+ {' '.join(cmd)}", flush=True)
    proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh attestation verify failed ({proc.returncode}):\n{proc.stdout}\n{proc.stderr}"
        )
    print("Verified GitHub artifact attestation cleanly", flush=True)
    return f"verified via gh attestation verify --repo {upstream_repo}"


def _open_decompressor(archive: Path) -> subprocess.Popen[bytes] | None:
    name = archive.name.lower()
    if name.endswith(".tar.zst"):
        # Upstream LLVM uses zstd --long=30 (1 GiB window); pass --long=31 so decoding succeeds.
        cmd = ["zstd", "-dc", "--long=31", str(archive)]
    elif name.endswith(".tar.xz"):
        if shutil.which("xz") is None:
            return None
        cmd = ["xz", "-dc", str(archive)]
    elif name.endswith((".tar.gz", ".tgz")):
        cmd = ["gzip", "-dc", str(archive)]
    else:
        raise ValueError(f"Unsupported upstream archive format: {archive}")
    print(f"+ {' '.join(cmd)} | <stream-prune>", flush=True)
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _safe_join(base: Path, rel_path: str) -> Path:
    dest = (base / rel_path).resolve()
    base_resolved = base.resolve()
    if dest != base_resolved and base_resolved not in dest.parents:
        raise RuntimeError(f"Refusing path traversal entry in tar: {rel_path}")
    return dest


def stream_extract_pruned(archive: Path, dest_dir: Path, *, zip_mode: bool = False) -> int:
    """Stream-extract only kept entries from an upstream tarball into dest_dir."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    proc = _open_decompressor(archive)
    kept_count = 0
    deferred_symlinks: list[tuple[Path, str]] = []

    def _consume_tar(tf: tarfile.TarFile) -> None:
        nonlocal kept_count
        for member in tf:
            rel = normalize_relpath(member.name)
            if not rel or not should_keep_relpath(rel):
                continue
            norm_parts = Path(rel).parts
            if ".." in norm_parts or Path(rel).is_absolute():
                raise RuntimeError(f"Refusing unsafe tar entry path: {rel}")

            target = dest_dir / rel
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                kept_count += 1
                continue

            target.parent.mkdir(parents=True, exist_ok=True)

            if member.issym():
                if zip_mode:
                    deferred_symlinks.append((target, member.linkname))
                else:
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    os.symlink(member.linkname, target)
                kept_count += 1
                continue

            if member.islnk():
                link_rel = normalize_relpath(member.linkname)
                link_src = _safe_join(dest_dir, link_rel) if link_rel else None
                if link_src and link_src.exists():
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    shutil.copy2(link_src, target)
                    kept_count += 1
                continue

            if member.isfile():
                src_f = tf.extractfile(member)
                if src_f is None:
                    continue
                with src_f, target.open("wb") as out_f:
                    shutil.copyfileobj(src_f, out_f, length=1024 * 1024)
                if os.name != "nt":
                    mode = member.mode & 0o777
                    if mode:
                        os.chmod(target, mode)
                kept_count += 1

    if proc is None:
        print(f"+ python tarfile r|xz {archive} | <stream-prune>", flush=True)
        with tarfile.open(archive, mode="r|xz") as tf:
            _consume_tar(tf)
    else:
        assert proc.stdout is not None
        try:
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tf:
                _consume_tar(tf)
        finally:
            proc.stdout.close()
            stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
            rc = proc.wait()
            if rc != 0:
                raise RuntimeError(f"Decompressor failed ({rc}): {stderr}")

    # Materialize symlinks as real files for Windows .zip packaging.
    if deferred_symlinks:
        pending = deferred_symlinks
        for _ in range(5):
            next_pending: list[tuple[Path, str]] = []
            progressed = False
            for link_path, link_target in pending:
                resolved = (link_path.parent / link_target)
                if resolved.exists() and not resolved.is_symlink():
                    shutil.copy2(resolved, link_path)
                    progressed = True
                elif resolved.exists():
                    next_pending.append((link_path, link_target))
                else:
                    print(f"Skipping dangling symlink for zip: {link_path} -> {link_target}", flush=True)
                    progressed = True
            pending = next_pending
            if not pending or not progressed:
                break

    print(f"Stream-extracted {kept_count} entries into {dest_dir}", flush=True)
    return kept_count


def _is_elf(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(4) == b"\x7fELF"
    except OSError:
        return False


def _is_macho(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            return fh.read(4) in MACHO_MAGICS
    except OSError:
        return False


def _mark_with_symlink_chain(path: Path, keep_set: set[Path], lib_dir: Path) -> None:
    cur = path
    for _ in range(10):
        if cur.parent != lib_dir:
            break
        keep_set.add(cur)
        if not cur.is_symlink():
            break
        target = Path(os.readlink(cur))
        cur = target if target.is_absolute() else (cur.parent / target)


def _prune_unused_top_level_libs_linux(top: Path) -> list[str]:
    lib_dir = top / "lib"
    bin_dir = top / "bin"
    if not lib_dir.is_dir() or not bin_dir.is_dir():
        return []

    needed: set[Path] = set()
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    lib_dir_resolved = lib_dir.resolve()

    for item in sorted(bin_dir.iterdir()):
        if item.is_symlink() or not item.is_file() or not _is_elf(item):
            continue
        proc = subprocess.run(
            ["ldd", str(item)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        for line in (proc.stdout + "\n" + proc.stderr).splitlines():
            if "not found" in line:
                raise RuntimeError(f"Unresolved shared lib in {item.name}: {line.strip()}")
            if "=>" in line:
                rhs = line.split("=>", 1)[1].strip()
                lib_path_str = rhs.split(" (", 1)[0].strip()
                if not lib_path_str or lib_path_str == "not":
                    continue
                lp = Path(lib_path_str)
                try:
                    lp_res = lp.resolve()
                except OSError:
                    continue
                if lp_res.parent == lib_dir_resolved:
                    _mark_with_symlink_chain(lp, needed, lib_dir)
                    needed.add(lp_res)

    removed: list[str] = []
    for item in sorted(lib_dir.iterdir()):
        if item.is_dir():
            continue
        if item.name.lower().startswith(ALWAYS_KEEP_LIB_PREFIXES):
            continue
        if item in needed:
            continue
        try:
            resolved = item.resolve()
        except OSError:
            resolved = item
        if resolved in needed and item.is_symlink():
            # Keep symlink only if its exact name matches a DT_NEEDED entry? Drop unversioned dev links.
            pass
        removed.append(item.name)
        item.unlink()
    return removed


def _extract_macho_rpaths(binary: Path) -> list[str]:
    proc = subprocess.run(
        ["otool", "-l", str(binary)],
        text=True,
        capture_output=True,
        check=True,
    )
    rpaths: list[str] = []
    lines = proc.stdout.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == "cmd LC_RPATH":
            for j in range(i + 1, min(i + 5, len(lines))):
                m = re.match(r"^\s*path\s+(.+?)\s+\(offset\s+\d+\)$", lines[j])
                if m:
                    rpaths.append(m.group(1))
                    break
    return rpaths


def _resolve_macho_dep_path(dep: str, binary: Path, rpaths: list[str]) -> Path | None:
    if dep.startswith(("/usr/lib/", "/System/Library/")):
        return None
    if dep.startswith("@loader_path/"):
        return binary.parent / dep.removeprefix("@loader_path/")
    if dep.startswith("@executable_path/"):
        return binary.parent / dep.removeprefix("@executable_path/")
    if dep.startswith("@rpath/"):
        suffix = dep.removeprefix("@rpath/")
        for rpath in rpaths:
            expanded = rpath
            if expanded.startswith("@loader_path"):
                expanded = str(binary.parent) + expanded.removeprefix("@loader_path")
            elif expanded.startswith("@executable_path"):
                expanded = str(binary.parent) + expanded.removeprefix("@executable_path")
            candidate = Path(expanded) / suffix
            if candidate.exists():
                return candidate
        return None
    return Path(dep)


def _prune_unused_top_level_libs_macos(top: Path) -> list[str]:
    lib_dir = top / "lib"
    bin_dir = top / "bin"
    if not lib_dir.is_dir() or not bin_dir.is_dir():
        return []

    lib_dir_resolved = lib_dir.resolve()
    needed: set[Path] = set()
    queue: list[Path] = [
        p for p in sorted(bin_dir.iterdir()) if not p.is_symlink() and p.is_file() and _is_macho(p)
    ]
    seen: set[Path] = set()

    while queue:
        cur = queue.pop()
        if cur in seen:
            continue
        seen.add(cur)
        rpaths = _extract_macho_rpaths(cur)
        proc = subprocess.run(
            ["otool", "-L", str(cur)],
            text=True,
            capture_output=True,
            check=True,
        )
        for line in proc.stdout.splitlines()[1:]:
            dep = line.strip().split(" (", 1)[0].strip()
            if not dep:
                continue
            cand = _resolve_macho_dep_path(dep, cur, rpaths)
            if cand is None or not cand.exists():
                continue
            try:
                cand_res = cand.resolve()
            except OSError:
                continue
            if cand_res.parent == lib_dir_resolved:
                _mark_with_symlink_chain(cand, needed, lib_dir)
                needed.add(cand_res)
                if cand_res not in seen:
                    queue.append(cand_res)

    removed: list[str] = []
    for item in sorted(lib_dir.iterdir()):
        if item.is_dir():
            continue
        if item.name.lower().startswith(ALWAYS_KEEP_LIB_PREFIXES):
            continue
        if item in needed:
            continue
        removed.append(item.name)
        item.unlink()
    return removed


def prune_unused_top_level_libs(top: Path, platform: str) -> list[str]:
    if platform.startswith("linux-") and sys.platform.startswith("linux"):
        return _prune_unused_top_level_libs_linux(top)
    if platform.startswith("macos-") and sys.platform == "darwin":
        return _prune_unused_top_level_libs_macos(top)
    return []


def verify_bin_symlinks(top: Path) -> None:
    bin_dir = top / "bin"
    if not bin_dir.is_dir():
        return
    broken: list[str] = []
    for item in sorted(bin_dir.iterdir()):
        if item.is_symlink() and not item.exists():
            broken.append(f"{item.name} -> {os.readlink(item)}")
    if broken:
        raise RuntimeError(f"Broken symlinks in bin/: {broken}")


def write_compliance_files(
    top: Path,
    *,
    license_src: Path,
    upstream_repo: str,
    version: str,
    upstream_asset: str,
    upstream_url: str,
    upstream_sha256: str,
    attestation_status: str,
    pruned_libs: list[str],
) -> None:
    license_dst = top / "LICENSE.TXT"
    if not license_dst.exists():
        shutil.copy2(license_src, license_dst)

    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    pruned_lines = [
        "llvm-clang-slim — Unofficial Pruned Redistribution Notice (Apache-2.0 §4(b))",
        "=" * 76,
        "",
        "This archive is an unofficial, pruned redistribution of an official upstream",
        f"LLVM Project binary release from https://github.com/{upstream_repo}.",
        "It is not produced, endorsed, or supported by the LLVM Project.",
        "",
        "Modification notice (Apache-2.0 Section 4(b)):",
        "The upstream archive was modified by removing components not required for a",
        "slim C/C++ compiler/linter/LSP/linker/sanitizer toolchain and repackaging the",
        "remaining unmodified binaries, headers, runtime libraries, and license notices.",
        "",
        f"Upstream repository:  https://github.com/{upstream_repo}",
        f"Upstream tag:         llvmorg-{version}",
        f"Upstream asset:       {upstream_asset}",
        f"Upstream URL:         {upstream_url}",
        f"Upstream SHA-256:     {upstream_sha256}",
        f"Attestation status:   {attestation_status}",
        f"Repackaged (UTC):     {now}",
        "",
        "Retained components:",
        *[f"  - {line}" for line in KEPT_SUMMARY],
        "",
        "Pruned components:",
        *[f"  - {line}" for line in PRUNED_SUMMARY],
    ]
    if pruned_libs:
        pruned_lines.append("")
        pruned_lines.append("Unreferenced top-level lib/ files removed after dependency check:")
        pruned_lines.extend(f"  - lib/{name}" for name in pruned_libs)

    (top / "PRUNED_FROM.txt").write_text("\n".join(pruned_lines) + "\n", encoding="utf-8")


def create_output_archive(staging_parent: Path, top_name: str, output: Path, fmt: str, zstd_level: int) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        output.unlink()

    if fmt == "tar.zst":
        tar_cmd = ["tar", "-cf", "-", "-C", str(staging_parent), top_name]
        # Avoid --long so plain `tar --zstd -xf` and mise extract without extra memory flags.
        zstd_cmd = ["zstd", "-T0", f"-{zstd_level}", "-o", str(output)]
        print(f"+ {' '.join(tar_cmd)} | {' '.join(zstd_cmd)}", flush=True)
        tar_proc = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert tar_proc.stdout is not None
        zstd_proc = subprocess.Popen(
            zstd_cmd, stdin=tar_proc.stdout, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        tar_proc.stdout.close()
        zstd_out, zstd_err = zstd_proc.communicate()
        tar_err = tar_proc.stderr.read() if tar_proc.stderr else b""
        tar_rc = tar_proc.wait()
        if tar_rc != 0:
            raise RuntimeError(f"tar failed ({tar_rc}): {tar_err.decode('utf-8', 'replace')}")
        if zstd_proc.returncode != 0:
            raise RuntimeError(
                f"zstd failed ({zstd_proc.returncode}): "
                f"{zstd_out.decode('utf-8', 'replace')}\n{zstd_err.decode('utf-8', 'replace')}"
            )
    elif fmt == "zip":
        top_dir = staging_parent / top_name
        print(f"Creating zip archive {output}", flush=True)
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for path in sorted(top_dir.rglob("*")):
                arcname = f"{top_name}/{path.relative_to(top_dir).as_posix()}"
                if path.is_dir():
                    if not any(path.iterdir()):
                        zi = zipfile.ZipInfo(f"{arcname}/")
                        zi.external_attr = 0o040755 << 16
                        zf.writestr(zi, b"")
                    continue
                zf.write(path, arcname)
    else:
        raise ValueError(f"Unsupported output archive format: {fmt}")


def directory_size_bytes(root: Path) -> int:
    total = 0
    for path in root.rglob("*"):
        if path.is_symlink() or not path.is_file():
            continue
        total += path.stat().st_size
    return total


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True)
    parser.add_argument("--platform", required=True)
    parser.add_argument("--upstream-repo", default="llvm/llvm-project")
    parser.add_argument("--upstream-asset", required=True)
    parser.add_argument("--upstream-url", default="")
    parser.add_argument("--upstream-file", type=Path, default=None, help="Use an already-downloaded tarball")
    parser.add_argument("--upstream-digest", default="")
    parser.add_argument("--attestation-url", default="")
    parser.add_argument("--attestation-file", type=Path, default=None)
    parser.add_argument("--require-attestation", action="store_true")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--archive-format", choices=("tar.zst", "zip"), required=True)
    parser.add_argument("--license-file", type=Path, default=Path(__file__).resolve().parent.parent / "LICENSE.TXT")
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--zstd-level", type=int, default=15)
    parser.add_argument("--keep-work", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if not args.license_file.exists():
        raise RuntimeError(f"LICENSE.TXT not found at {args.license_file}")

    cleanup = args.work_dir is None and not args.keep_work
    work_dir = args.work_dir or Path(tempfile.mkdtemp(prefix="llvm-slim-repack-"))
    work_dir.mkdir(parents=True, exist_ok=True)
    top_name = f"llvm-clang-slim-{args.version}-{args.platform}"
    staging_parent = work_dir / "staging"
    top_dir = staging_parent / top_name
    if staging_parent.exists():
        shutil.rmtree(staging_parent)
    top_dir.mkdir(parents=True, exist_ok=True)

    try:
        if args.upstream_file is not None:
            upstream_path = args.upstream_file.resolve()
        else:
            if not args.upstream_url:
                raise RuntimeError("Either --upstream-url or --upstream-file must be provided")
            upstream_path = work_dir / args.upstream_asset
            download_file(args.upstream_url, upstream_path)

        actual_sha = verify_sha256(upstream_path, args.upstream_digest)

        attestation_status = "not provided upstream"
        bundle_path: Path | None = None
        if args.attestation_file is not None:
            bundle_path = args.attestation_file.resolve()
        elif args.attestation_url:
            bundle_path = work_dir / f"{args.upstream_asset}.jsonl"
            download_file(args.attestation_url, bundle_path)

        if bundle_path is not None:
            attestation_status = verify_attestation(upstream_path, bundle_path, args.upstream_repo)
        elif args.require_attestation:
            raise RuntimeError("Attestation required (--require-attestation) but no bundle provided")

        stream_extract_pruned(upstream_path, top_dir, zip_mode=(args.archive_format == "zip"))
        verify_bin_symlinks(top_dir)
        pruned_libs = prune_unused_top_level_libs(top_dir, args.platform)
        if pruned_libs:
            print(f"Pruned {len(pruned_libs)} unused top-level lib/ entries: {pruned_libs}", flush=True)

        # Ensure include/ exists even if upstream omitted it (layout consistency).
        (top_dir / "include").mkdir(exist_ok=True)

        write_compliance_files(
            top_dir,
            license_src=args.license_file,
            upstream_repo=args.upstream_repo,
            version=args.version,
            upstream_asset=args.upstream_asset,
            upstream_url=args.upstream_url or f"local://{args.upstream_asset}",
            upstream_sha256=actual_sha,
            attestation_status=attestation_status,
            pruned_libs=pruned_libs,
        )

        unpacked_bytes = directory_size_bytes(top_dir)
        create_output_archive(staging_parent, top_name, args.output.resolve(), args.archive_format, args.zstd_level)
        compressed_bytes = args.output.resolve().stat().st_size
        print(
            f"Done: {args.output.name} "
            f"(compressed={compressed_bytes / 1048576:.1f} MiB, unpacked={unpacked_bytes / 1048576:.1f} MiB)",
            flush=True,
        )
        return 0
    finally:
        if cleanup:
            shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
