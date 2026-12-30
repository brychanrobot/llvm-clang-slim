from __future__ import annotations

import discover_releases as dr
import repackage as rp


def _asset(name: str, digest: str = "") -> dict:
    return {
        "name": name,
        "browser_download_url": f"https://example.invalid/download/{name}",
        "digest": digest,
    }


def test_extract_stable_version_filters_prereleases_drafts_and_non_semver() -> None:
    assert dr.extract_stable_version({"tag_name": "llvmorg-23.1.8", "draft": False, "prerelease": False}) == "23.1.8"
    assert dr.extract_stable_version({"tag_name": "llvmorg-22.1.0", "draft": False, "prerelease": False}) == "22.1.0"
    assert dr.extract_stable_version({"tag_name": "llvmorg-23.1.0-rc3", "draft": False, "prerelease": True}) is None
    assert dr.extract_stable_version({"tag_name": "llvmorg-23.1.0-rc1", "draft": False, "prerelease": False}) is None
    assert dr.extract_stable_version({"tag_name": "llvmorg-24-init", "draft": False, "prerelease": False}) is None
    assert dr.extract_stable_version({"tag_name": "llvmorg-23.0.0.3", "draft": False, "prerelease": False}) is None
    assert dr.extract_stable_version({"tag_name": "llvmorg-23.1.8", "draft": True, "prerelease": False}) is None
    assert dr.extract_stable_version({"tag_name": "llvmorg-23.1.8", "draft": False, "prerelease": True}) is None


def test_select_upstream_asset_prefers_zst_over_xz() -> None:
    assets = [
        _asset("LLVM-23.1.8-Linux-X64.tar.xz"),
        _asset("LLVM-23.1.8-Linux-X64.tar.zst"),
        _asset("LLVM-23.1.8-Linux-ARM64.tar.xz"),
        _asset("clang+llvm-23.1.8-aarch64-pc-windows-msvc.tar.xz"),
        _asset("clang+llvm-23.1.8-aarch64-pc-windows-msvc.tar.zst"),
    ]
    assert dr.select_upstream_asset("linux-x86_64", "23.1.8", assets)["name"] == "LLVM-23.1.8-Linux-X64.tar.zst"
    assert dr.select_upstream_asset("linux-aarch64", "23.1.8", assets)["name"] == "LLVM-23.1.8-Linux-ARM64.tar.xz"
    assert (
        dr.select_upstream_asset("windows-aarch64", "23.1.8", assets)["name"]
        == "clang+llvm-23.1.8-aarch64-pc-windows-msvc.tar.zst"
    )
    assert dr.select_upstream_asset("macos-aarch64", "23.1.8", assets) is None


def test_select_upstream_asset_macos_fallback_and_zst_preference() -> None:
    assets_xz = [
        _asset("clang+llvm-21.1.0-arm64-apple-darwin23.6.tar.xz"),
    ]
    assert (
        dr.select_upstream_asset("macos-aarch64", "21.1.0", assets_xz)["name"]
        == "clang+llvm-21.1.0-arm64-apple-darwin23.6.tar.xz"
    )

    assets_both = [
        _asset("clang+llvm-21.1.0-arm64-apple-darwin23.6.tar.xz"),
        _asset("clang+llvm-21.1.0-arm64-apple-darwin23.6.tar.zst"),
    ]
    assert (
        dr.select_upstream_asset("macos-aarch64", "21.1.0", assets_both)["name"]
        == "clang+llvm-21.1.0-arm64-apple-darwin23.6.tar.zst"
    )


def test_build_matrix_macos_present_22_1_0_vs_absent_23_1_8() -> None:
    rel_22 = {
        "tag_name": "llvmorg-22.1.0",
        "draft": False,
        "prerelease": False,
        "assets": [
            _asset("LLVM-22.1.0-Linux-X64.tar.xz", "sha256:aaa"),
            _asset("LLVM-22.1.0-Linux-X64.tar.xz.jsonl"),
            _asset("LLVM-22.1.0-Linux-ARM64.tar.xz", "sha256:bbb"),
            _asset("LLVM-22.1.0-macOS-ARM64.tar.xz", "sha256:ccc"),
            _asset("LLVM-22.1.0-macOS-ARM64.tar.xz.jsonl"),
            _asset("clang+llvm-22.1.0-x86_64-pc-windows-msvc.tar.xz", "sha256:ddd"),
            _asset("clang+llvm-22.1.0-aarch64-pc-windows-msvc.tar.xz", "sha256:eee"),
        ],
    }
    entries_22 = dr.build_matrix_entries(rel_22, set())
    platforms_22 = [e["platform"] for e in entries_22]
    assert platforms_22 == [
        "linux-x86_64",
        "linux-aarch64",
        "macos-aarch64",
        "windows-x86_64",
        "windows-aarch64",
    ]
    macos_entry = next(e for e in entries_22 if e["platform"] == "macos-aarch64")
    assert macos_entry["runner"] == "macos-latest"
    assert macos_entry["output_asset"] == "llvm-clang-slim-22.1.0-macos-aarch64.tar.zst"
    assert macos_entry["attestation_url"].endswith("LLVM-22.1.0-macOS-ARM64.tar.xz.jsonl")
    assert macos_entry["upstream_digest"] == "sha256:ccc"

    rel_23 = {
        "tag_name": "llvmorg-23.1.8",
        "draft": False,
        "prerelease": False,
        "assets": [
            _asset("LLVM-23.1.8-Linux-X64.tar.zst"),
            _asset("LLVM-23.1.8-Linux-ARM64.tar.zst"),
            _asset("clang+llvm-23.1.8-aarch64-pc-windows-msvc.tar.zst"),
        ],
    }
    entries_23 = dr.build_matrix_entries(rel_23, set())
    assert [e["platform"] for e in entries_23] == [
        "linux-x86_64",
        "linux-aarch64",
        "windows-aarch64",
    ]


def test_build_matrix_staggered_missing_assets_and_force() -> None:
    rel = {
        "tag_name": "llvmorg-23.1.8",
        "draft": False,
        "prerelease": False,
        "assets": [
            _asset("LLVM-23.1.8-Linux-X64.tar.zst"),
            _asset("LLVM-23.1.8-Linux-ARM64.tar.zst"),
            _asset("clang+llvm-23.1.8-x86_64-pc-windows-msvc.tar.zst"),
        ],
    }
    existing = {
        "llvm-clang-slim-23.1.8-linux-x86_64.tar.zst",
        "llvm-clang-slim-23.1.8-linux-aarch64.tar.zst",
    }
    missing = dr.build_matrix_entries(rel, existing)
    assert [e["platform"] for e in missing] == ["windows-x86_64"]

    forced = dr.build_matrix_entries(rel, existing, force=True)
    assert [e["platform"] for e in forced] == [
        "linux-x86_64",
        "linux-aarch64",
        "windows-x86_64",
    ]


def test_prune_patterns_keep_required_toolchain_and_drop_bloat() -> None:
    kept = [
        "LICENSE.TXT",
        "bin/clang",
        "bin/clang++",
        "bin/clang-23",
        "bin/clang-cl",
        "bin/clang-cpp",
        "bin/clang-tidy",
        "bin/clang-format",
        "bin/clangd",
        "bin/lld",
        "bin/ld.lld",
        "bin/lld-link",
        "bin/llvm-ar",
        "bin/llvm-ranlib",
        "bin/llvm-nm",
        "bin/llvm-objcopy",
        "bin/llvm-objdump",
        "bin/llvm-symbolizer",
        "bin/llvm-cov",
        "bin/llvm-profdata",
        "bin/llvm-strip",
        "bin/clang.exe",
        "bin/clang++.exe",
        "bin/vcruntime140.dll",
        "lib/clang/23/include/stddef.h",
        "lib/clang/23/lib/x86_64-unknown-linux-gnu/libclang_rt.asan.a",
        "lib/clang/23/lib/x86_64-unknown-linux-gnu/libclang_rt.fuzzer.a",
        "lib/clang/23/share/asan_ignorelist.txt",
        "lib/x86_64-unknown-linux-gnu/libc++.so.1.0",
        "lib/x86_64-unknown-linux-gnu/libc++.a",
        "lib/x86_64-unknown-linux-gnu/libunwind.so.1.0",
        "lib/c++/libc++.1.dylib",
        "lib/libclang-cpp.so.23.1",
        "include/c++/v1/vector",
        "include/x86_64-unknown-linux-gnu/c++/v1/__config_site",
        "include/libunwind.h",
        "share/libc++/v1/std/vector.inc",
        "share/licenses/foo.txt",
    ]
    for path in kept:
        assert rp.should_keep_relpath(path), f"Expected to keep {path}"

    pruned = [
        "bin/flang-23",
        "bin/flang",
        "bin/mlir-opt",
        "bin/lldb",
        "bin/lldb-server",
        "bin/llvm-bolt",
        "bin/clang-repl",
        "bin/clang-check",
        "bin/clang-tblgen",
        "bin/opt",
        "bin/llc",
        "bin/dsymutil",
        "bin/liblldb.dll",
        "bin/mlir_c_runner_utils.dll",
        "lib/libLLVMCore.a",
        "lib/libclangAST.a",
        "lib/LLVMCore.lib",
        "lib/clangAST.lib",
        "lib/libFIRBuilder.a",
        "lib/liblldb.so.23.1.8",
        "lib/libmlir_c_runner_utils.so.23.1",
        "lib/LLVMPolly.so",
        "lib/cmake/llvm/LLVMConfig.cmake",
        "lib/x86_64-unknown-linux-gnu/cmake/openmp/FindOpenMPTarget.cmake",
        "lib/python3.14/site-packages/lldb/__init__.py",
        "lib/clang/23/finclude/ieee_arithmetic.mod",
        "lib/clang/23/lib/x86_64-unknown-linux-gnu/libflang_rt.runtime.a",
        "include/llvm/IR/Module.h",
        "include/clang/AST/Decl.h",
        "include/mlir/IR/MLIRContext.h",
        "include/flang/Common/idioms.h",
        "include/lldb/API/LLDB.h",
        "include/lld/Common/Driver.h",
        "include/polly/CodeGen/CodegenCleanup.h",
        "share/man/man1/clang.1",
        "share/opt-viewer/opt-viewer.py",
        "share/scan-build/scanview.css",
        "share/scan-view/ScanView.py",
        "share/clang-doc/index.html",
        "libexec/ccc-analyzer",
    ]
    for path in pruned:
        assert not rp.should_keep_relpath(path), f"Expected to prune {path}"


def test_normalize_relpath() -> None:
    assert rp.normalize_relpath("LLVM-23.1.8-Linux-X64/bin/clang") == "bin/clang"
    assert rp.normalize_relpath("./LLVM-23.1.8-Linux-X64/lib/clang/23/include/stdint.h") == "lib/clang/23/include/stdint.h"
    assert rp.normalize_relpath("LLVM-23.1.8-Linux-X64/") == ""
    assert rp.normalize_relpath("LLVM-23.1.8-Linux-X64") == ""


def test_zip_preserves_empty_include_dir_and_macos_sibling_rpath(tmp_path) -> None:
    import smoke_test as st

    staging = tmp_path / "staging"
    top_name = "llvm-clang-slim-22.1.0-windows-x86_64"
    top = staging / top_name
    (top / "bin").mkdir(parents=True)
    (top / "lib").mkdir(parents=True)
    (top / "include").mkdir(parents=True)
    (top / "bin" / "clang.exe").write_bytes(b"mz")
    (top / "LICENSE.TXT").write_text("Apache License", encoding="utf-8")
    (top / "PRUNED_FROM.txt").write_text("llvmorg-22.1.0", encoding="utf-8")

    out_zip = tmp_path / f"{top_name}.zip"
    rp.create_output_archive(staging, top_name, out_zip, "zip", 15)

    extracted = tmp_path / "extracted"
    extracted.mkdir()
    st.extract_archive(out_zip, extracted)
    assert (extracted / top_name / "include").is_dir()

    lib_dir = tmp_path / "lib"
    lib_dir.mkdir()
    dylib = lib_dir / "libc++.1.0.dylib"
    dylib.write_bytes(b"")
    sibling = lib_dir / "libc++abi.1.dylib"
    sibling.write_bytes(b"")
    assert st._resolve_macho_dep("@rpath/libc++abi.1.dylib", dylib, []) is True
    assert st._resolve_macho_dep("@rpath/missing.dylib", dylib, []) is False
