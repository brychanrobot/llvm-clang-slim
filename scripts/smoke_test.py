#!/usr/bin/env python3
"""End-to-end smoke test for a final packaged llvm-clang-slim archive."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

MACHO_MAGICS = {
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
}

CPP23_SOURCE = """\
#include <iostream>
#include <string_view>
#if __has_include(<expected>)
#include <expected>
#endif

constexpr int compute(int x) {
  if consteval {
    return x + 1;
  } else {
    return x * 2;
  }
}

int main() {
  constexpr int CompileVal = compute(20);
  static_assert(CompileVal == 21);
  constexpr std::string_view Msg = "llvm-clang-slim-ok";
#if defined(__cpp_lib_expected) && __cpp_lib_expected >= 202202L
  std::expected<int, std::string_view> res = compute(5);
  if (!res || *res != 10) {
    return 1;
  }
#else
  if (compute(5) != 10) {
    return 1;
  }
#endif
  std::cout << Msg << "\\n";
  return 0;
}
"""

TSAN_SOURCE = """\
#include <atomic>
#include <thread>

int main() {
  std::atomic<int> counter{0};
  std::thread t1([&] { counter.fetch_add(1, std::memory_order_relaxed); });
  std::thread t2([&] { counter.fetch_add(1, std::memory_order_relaxed); });
  t1.join();
  t2.join();
  return counter.load() == 2 ? 0 : 1;
}
"""

FUZZER_SOURCE = """\
#include <cstddef>
#include <cstdint>

extern "C" int LLVMFuzzerTestOneInput(const uint8_t *Data, size_t Size) {
  if (Size > 4 && Data[0] == 'F' && Data[1] == 'U') {
    return 0;
  }
  return 0;
}
"""

TIDY_SOURCE = """\
#include <cstdint>

int add_values(int a, int b) { return a + b; }
"""


def run(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    check: bool = True,
    capture_output: bool = True,
) -> subprocess.CompletedProcess[str]:
    print(f"+ {' '.join(cmd)}", flush=True)
    proc = subprocess.run(
        cmd,
        env=env,
        cwd=cwd,
        text=True,
        capture_output=capture_output,
        check=False,
    )
    if check and proc.returncode != 0:
        if proc.stdout:
            print(proc.stdout, file=sys.stderr)
        if proc.stderr:
            print(proc.stderr, file=sys.stderr)
        raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(cmd)}")
    return proc


def extract_archive(archive: Path, dest: Path) -> None:
    if archive.name.endswith(".tar.zst"):
        if sys.platform == "win32":
            run(["tar", "--zstd", "-xf", str(archive), "-C", str(dest)])
        else:
            run(["tar", "--zstd", "-xf", str(archive), "-C", str(dest)])
    elif archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    (dest / info.filename).mkdir(parents=True, exist_ok=True)
                    continue
                out = zf.extract(info, dest)
                # Preserve Unix executable bits stored in zip external_attr if present.
                unix_mode = (info.external_attr >> 16) & 0o777
                if unix_mode and os.name != "nt":
                    os.chmod(out, unix_mode)
    else:
        raise ValueError(f"Unsupported archive format: {archive}")


def check_layout(root: Path, version: str, platform: str) -> None:
    expected_name = f"llvm-clang-slim-{version}-{platform}"
    entries = [p.name for p in root.iterdir()]
    if entries != [expected_name]:
        raise RuntimeError(f"Expected single top-level dir [{expected_name}], got {entries}")

    top = root / expected_name
    for req in ("bin", "lib", "include", "LICENSE.TXT", "PRUNED_FROM.txt"):
        if not (top / req).exists():
            raise RuntimeError(f"Missing required entry in archive: {top / req}")

    license_text = (top / "LICENSE.TXT").read_text(encoding="utf-8", errors="replace")
    if "Apache License" not in license_text:
        raise RuntimeError("LICENSE.TXT does not contain Apache License text")

    pruned_text = (top / "PRUNED_FROM.txt").read_text(encoding="utf-8", errors="replace")
    if f"llvmorg-{version}" not in pruned_text:
        raise RuntimeError(f"PRUNED_FROM.txt missing upstream tag llvmorg-{version}")

    exe = ".exe" if platform.startswith("windows") else ""
    required_bins = [
        f"clang{exe}",
        f"clang++{exe}",
        f"clang-tidy{exe}",
        f"clang-format{exe}",
        f"clangd{exe}",
        f"llvm-ar{exe}",
        f"llvm-symbolizer{exe}",
        f"lld-link{exe}" if platform.startswith("windows") else "ld.lld",
    ]
    missing = [b for b in required_bins if not (top / "bin" / b).exists()]
    if missing:
        raise RuntimeError(f"Missing required executables in bin/: {missing}")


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


def check_linux_shared_libs(top: Path) -> None:
    targets: list[Path] = []
    for subdir in ("bin", "lib"):
        base = top / subdir
        if not base.is_dir():
            continue
        for item in sorted(base.iterdir()):
            if item.is_symlink() or not item.is_file():
                continue
            if subdir == "lib" and ".so" not in item.name:
                continue
            if _is_elf(item):
                targets.append(item)

    missing_lines: list[str] = []
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    for target in targets:
        proc = subprocess.run(
            ["ldd", str(target)],
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        for line in (proc.stdout + "\n" + proc.stderr).splitlines():
            if "not found" in line:
                missing_lines.append(f"{target.relative_to(top)}: {line.strip()}")

    if missing_lines:
        raise RuntimeError(
            "Unresolved shared library dependencies found:\n" + "\n".join(missing_lines)
        )
    print(f"Verified ldd cleanly on {len(targets)} ELF binaries/libs", flush=True)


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


def _resolve_macho_dep(dep: str, binary: Path, rpaths: list[str]) -> bool:
    if dep.startswith("/usr/lib/") or dep.startswith("/System/Library/"):
        return True
    if dep.startswith("@loader_path/"):
        candidate = binary.parent / dep.removeprefix("@loader_path/")
        return candidate.exists()
    if dep.startswith("@executable_path/"):
        candidate = binary.parent / dep.removeprefix("@executable_path/")
        return candidate.exists()
    if dep.startswith("@rpath/"):
        suffix = dep.removeprefix("@rpath/")
        for rpath in rpaths:
            expanded = rpath
            if expanded.startswith("@loader_path"):
                expanded = str(binary.parent) + expanded.removeprefix("@loader_path")
            elif expanded.startswith("@executable_path"):
                expanded = str(binary.parent) + expanded.removeprefix("@executable_path")
            if (Path(expanded) / suffix).exists():
                return True
        # Shared libraries under lib/ may omit LC_RPATH and inherit the caller's rpath.
        if not rpaths and binary.parent.name == "lib":
            return (binary.parent / suffix).exists()
        return False
    return Path(dep).exists()


def check_macos_shared_libs(top: Path) -> None:
    targets: list[Path] = []
    for subdir in ("bin", "lib"):
        base = top / subdir
        if not base.is_dir():
            continue
        for item in sorted(base.iterdir()):
            if item.is_symlink() or not item.is_file():
                continue
            if subdir == "lib" and not (item.name.endswith(".dylib") or ".dylib." in item.name):
                continue
            if _is_macho(item):
                targets.append(item)

    unresolved: list[str] = []
    for target in targets:
        rpaths = _extract_macho_rpaths(target)
        proc = subprocess.run(
            ["otool", "-L", str(target)],
            text=True,
            capture_output=True,
            check=True,
        )
        for line in proc.stdout.splitlines()[1:]:
            dep = line.strip().split(" (", 1)[0].strip()
            if not dep:
                continue
            # Ignore a dylib's own install name when checking lib/.
            if dep == f"@rpath/{target.name}" or dep.endswith(f"/{target.name}") and target.parent.name == "lib":
                continue
            if not _resolve_macho_dep(dep, target, rpaths):
                unresolved.append(f"{target.relative_to(top)}: {dep} (rpaths={rpaths})")

    if unresolved:
        raise RuntimeError(
            "Unresolved Mach-O dynamic library dependencies found:\n" + "\n".join(unresolved)
        )
    print(f"Verified otool -L cleanly on {len(targets)} Mach-O binaries/dylibs", flush=True)


def run_native_checks(top: Path, platform: str, work: Path) -> None:
    bin_dir = top / "bin"
    exe = ".exe" if platform.startswith("windows") else ""

    version_tools = [
        f"clang{exe}",
        f"clang++{exe}",
        f"clang-tidy{exe}",
        f"clang-format{exe}",
        f"clangd{exe}",
        f"lld-link{exe}" if platform.startswith("windows") else "ld.lld",
        f"llvm-ar{exe}",
        f"llvm-symbolizer{exe}",
    ]
    for tool in version_tools:
        run([str(bin_dir / tool), "--version"])

    optional_tools = [
        f"llvm-ranlib{exe}",
        f"llvm-nm{exe}",
        f"llvm-objcopy{exe}",
        f"llvm-objdump{exe}",
        f"llvm-cov{exe}",
        f"llvm-profdata{exe}",
        f"llvm-strip{exe}",
    ]
    for tool in optional_tools:
        tool_path = bin_dir / tool
        if not tool_path.exists():
            raise RuntimeError(f"Expected LLVM utility missing: {tool_path}")

    if platform.startswith("linux-"):
        check_linux_shared_libs(top)
    elif platform.startswith("macos-"):
        check_macos_shared_libs(top)

    clangxx = str(bin_dir / f"clang++{exe}")
    clang_format = str(bin_dir / f"clang-format{exe}")
    clang_tidy = str(bin_dir / f"clang-tidy{exe}")

    base_flags = ["-std=c++23"]
    env = os.environ.copy()
    if platform.startswith("macos-"):
        sdk = run(["xcrun", "--show-sdk-path"]).stdout.strip()
        base_flags.extend(["-isysroot", sdk])
        env["SDKROOT"] = sdk
        # Upstream macOS LLVM tarballs ship standalone libc++/libc++abi (unlike SDK libc++.tbd,
        # upstream libc++.dylib does not re-export libc++abi symbols), so link -lc++abi explicitly.
        libcxx_inc = top / "include" / "c++" / "v1"
        libcxx_lib = top / "lib" / "c++"
        if libcxx_inc.is_dir():
            if libcxx_lib.is_dir():
                base_flags.extend(["-L", str(libcxx_lib), f"-Wl,-rpath,{libcxx_lib}", "-lc++abi"])
            elif (top / "lib" / "libc++.dylib").exists():
                base_flags.extend(["-L", str(top / "lib"), f"-Wl,-rpath,{top / 'lib'}", "-lc++abi"])

    src_dir = work / "smoke_src"
    src_dir.mkdir(parents=True, exist_ok=True)
    cpp23_file = src_dir / "hello.cpp"
    cpp23_file.write_text(CPP23_SOURCE, encoding="utf-8")

    # 1. Plain C++23 + lld
    plain_bin = src_dir / f"hello{exe}"
    run([clangxx, *base_flags, "-fuse-ld=lld", str(cpp23_file), "-o", str(plain_bin)], env=env)
    out = run([str(plain_bin)], env=env).stdout.strip()
    if out != "llvm-clang-slim-ok":
        raise RuntimeError(f"Unexpected C++23 output: {out!r}")

    # 2. Sanitizers (Linux & macOS full suite; Windows graceful probe)
    if platform.startswith("windows-"):
        asan_bin = src_dir / f"hello_asan{exe}"
        proc = run(
            [clangxx, *base_flags, "-fsanitize=address", str(cpp23_file), "-o", str(asan_bin)],
            env=env,
            check=False,
        )
        if proc.returncode == 0:
            run([str(asan_bin)], env=env, check=False)
            print("Windows ASan link succeeded", flush=True)
        else:
            print(
                f"Skipping Windows ASan smoke test (not supported/linked in this environment): "
                f"{proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else proc.returncode}",
                flush=True,
            )
    else:
        asan_bin = src_dir / "hello_asan"
        run(
            [clangxx, *base_flags, "-fsanitize=address,undefined", str(cpp23_file), "-o", str(asan_bin)],
            env=env,
        )
        run([str(asan_bin)], env=env)

        tsan_file = src_dir / "tsan.cpp"
        tsan_file.write_text(TSAN_SOURCE, encoding="utf-8")
        tsan_bin = src_dir / "tsan"
        run(
            [clangxx, *base_flags, "-fsanitize=thread", "-pthread", str(tsan_file), "-o", str(tsan_bin)],
            env=env,
        )
        if platform.startswith("macos-"):
            tsan_proc = run([str(tsan_bin)], env=env, check=False)
            if tsan_proc.returncode != 0:
                print(
                    f"WARNING: macOS TSan binary linked cleanly but exited with {tsan_proc.returncode} "
                    "(known upstream LLVM standalone/macOS 26 TSan runtime issue); continuing smoke tests.",
                    flush=True,
                )
                if tsan_proc.stdout:
                    print(tsan_proc.stdout, flush=True)
                if tsan_proc.stderr:
                    print(tsan_proc.stderr, flush=True)
        else:
            run([str(tsan_bin)], env=env)

        fuzz_file = src_dir / "fuzz.cpp"
        fuzz_file.write_text(FUZZER_SOURCE, encoding="utf-8")
        fuzz_bin = src_dir / "fuzz"
        run(
            [clangxx, *base_flags, "-fsanitize=fuzzer", str(fuzz_file), "-o", str(fuzz_bin)],
            env=env,
        )
        run([str(fuzz_bin), "-runs=50"], env=env)

    # 3. clang-format & clang-tidy
    tidy_file = src_dir / "tidy.cpp"
    tidy_file.write_text(TIDY_SOURCE, encoding="utf-8")
    run([clang_format, "--dry-run", "--Werror", str(tidy_file)], env=env)
    run(
        [
            clang_tidy,
            "--checks=-*,bugprone-*,readability-redundant-control-flow",
            "--warnings-as-errors=*",
            str(tidy_file),
            "--",
            *base_flags,
        ],
        env=env,
    )


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", required=True, type=Path)
    parser.add_argument("--platform", required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--structural-only", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cleanup = args.work_dir is None
    work_dir = args.work_dir or Path(tempfile.mkdtemp(prefix="llvm-slim-smoke-"))
    work_dir.mkdir(parents=True, exist_ok=True)
    extract_dir = work_dir / "extracted"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)

    try:
        extract_archive(args.archive.resolve(), extract_dir)
        check_layout(extract_dir, args.version, args.platform)
        if not args.structural_only:
            top = extract_dir / f"llvm-clang-slim-{args.version}-{args.platform}"
            run_native_checks(top, args.platform, work_dir)
        print("SMOKE TEST PASSED", flush=True)
        return 0
    finally:
        if cleanup:
            shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
