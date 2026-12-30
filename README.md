# llvm-clang-slim

> **Unofficial pruned redistribution** of official upstream [LLVM Project](https://github.com/llvm/llvm-project) binary releases, packaged for [`mise`](https://mise.jdx.dev/).
>
> This repository is **not** produced, endorsed, sponsored, or supported by the LLVM Project. "LLVM" and "Clang" are trademarks of the LLVM Foundation (Apache-2.0 Section 6).

Upstream `llvm/llvm-project` release archives weigh 1–2 GiB compressed (and 8–10+ GiB unpacked) because they bundle `flang`, `mlir`, `lldb`, `bolt`, `polly`, compiler-developer static libraries, and LLVM/Clang headers. This repository verifies upstream SHA-256 digests and GitHub artifact attestations, strips components unneeded for a C/C++ build/lint/LSP/sanitizer toolchain, and publishes compact `mise`-ready archives with Apache-2.0 `LICENSE.TXT` and `PRUNED_FROM.txt` notices inside every archive.

## Usage (`mise.toml`)

```toml
[tools]
"github:brychanrobot/llvm-clang-slim" = "23.1.8"
```

No `asset_pattern` override is needed — release tags strip `llvmorg-` and archive names follow `mise`'s auto-detected layout (`llvm-clang-slim-<ver>-<platform>/bin`).

## Supported Platforms

| Platform | Upstream asset | Published asset |
| --- | --- | --- |
| `linux-x86_64` | `LLVM-<v>-Linux-X64.tar.{zst,xz}` | `llvm-clang-slim-<v>-linux-x86_64.tar.zst` |
| `linux-aarch64` | `LLVM-<v>-Linux-ARM64.tar.{zst,xz}` | `llvm-clang-slim-<v>-linux-aarch64.tar.zst` |
| `macos-aarch64` | `LLVM-<v>-macOS-ARM64.tar.{zst,xz}` (fallback `clang+llvm-<v>-arm64-apple-darwin*.tar.{zst,xz}`) | `llvm-clang-slim-<v>-macos-aarch64.tar.zst` (only when published upstream) |
| `windows-x86_64` | `clang+llvm-<v>-x86_64-pc-windows-msvc.tar.{zst,xz}` | `llvm-clang-slim-<v>-windows-x86_64.zip` |
| `windows-aarch64` | `clang+llvm-<v>-aarch64-pc-windows-msvc.tar.{zst,xz}` | `llvm-clang-slim-<v>-windows-aarch64.zip` |

Every release also ships `SHA256SUMS.txt` generated across all published binary archives. Upstream macOS archives are included whenever published and skipped gracefully when absent (for example, `23.1.8` currently ships Linux and Windows ARM64 only). The `publish` job publishes whichever platform archives succeed even if another runner leg fails (e.g. during transient GitHub macOS capacity outages), and the 6-hour scheduled sync retries missing platforms idempotently.

> **macOS notes:** Upstream macOS `compiler-rt` runtimes (TSan/libFuzzer) link Apple's system `/usr/lib/libc++.1.dylib`, while the archive also bundles standalone `include/c++/v1` and `lib/libc++.dylib`. When compiling with sanitizers or libFuzzer on macOS, pair with the SDK headers (`-nostdinc++ -isystem "$(xcrun --show-sdk-path)/usr/include/c++/v1"`) to avoid loading two conflicting `libc++` runtimes. If instead you explicitly link the bundled `lib/libc++.dylib`, also pass `-lc++abi`. Additionally, upstream LLVM 22.1.0's `libclang_rt.tsan_osx_dynamic.dylib` links cleanly but currently segfaults at runtime on macOS 26 (`macos-latest`).

## Kept vs. Pruned Components

**Kept:**
- Compilers and driver symlinks: `clang`, `clang++`, `clang-cl`, `clang-cpp`, `clang-<major>`
- Linting, formatting, and LSP: `clang-tidy`, `clang-format`, `clangd`
- Linkers: `lld`, `ld.lld`, `lld-link`, `ld64.lld`, `wasm-ld`
- Binary utilities: `llvm-ar`, `llvm-ranlib`, `llvm-lib`, `llvm-dlltool`, `llvm-nm`, `llvm-objcopy`, `llvm-objdump`, `llvm-readobj`, `llvm-readelf`, `llvm-symbolizer`, `llvm-addr2line`, `llvm-cov`, `llvm-profdata`, `llvm-strip`
- `lib/clang/` builtin headers, `compiler-rt` runtimes (ASan, UBSan, TSan, MSan, libFuzzer, profile), and sanitizer share configs (excluding Fortran `finclude/` and `libflang_rt*`)
- Runtime `.so` / `.dylib` / `.dll` libraries required by the kept binaries
- `libc++`, `libc++abi`, `libunwind`, and `libomp` headers, libraries, and C++ module sources (`share/libc++/`) where present
- `LICENSE.TXT`, any upstream `NOTICE*` / `share/licenses/`, and `PRUNED_FROM.txt`

**Pruned:**
- `flang` / Fortran binaries, libraries, and headers
- `mlir`, `lldb`, `bolt`, `polly`, `opt`, `llc`, `lli`, `tblgen`, and extra refactoring tools (`clang-repl`, `clang-check`, `clang-doc`, etc.)
- Compiler-developer static libraries (`lib/*.a`, `lib/*.lib`) and CMake configs (`lib/cmake/`, `lib/*/cmake/`)
- Compiler-developer headers (`include/llvm*`, `include/clang*`, `include/mlir*`, `include/flang*`, `include/lldb*`, `include/lld*`, `include/polly*`, `include/bolt*`)
- Unreferenced top-level shared libraries (dropped automatically after `ldd` / `otool -L` inspection)
- `share/man`, `share/opt-viewer`, `share/scan-*`, `share/clang*`, `share/gdb`, and `libexec/`

## Licensing & Compliance

Licensed under **Apache-2.0 WITH LLVM-exception** — see [`LICENSE.TXT`](LICENSE.TXT) (exact upstream copy from `llvm/llvm-project`). Every published archive includes both `LICENSE.TXT` and `PRUNED_FROM.txt` documenting the upstream release tag, asset URL, SHA-256 digest, attestation status, pruned components, and Apache-2.0 §4(b) modification notice.

## Development

```bash
pytest -v
```

The packaging scripts (`scripts/discover_releases.py`, `scripts/repackage.py`, `scripts/smoke_test.py`) use only the Python standard library.
