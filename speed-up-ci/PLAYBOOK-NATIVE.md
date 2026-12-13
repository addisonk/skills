# Swift, Xcode, macOS, Rust & Tauri Playbook

Load when the repository builds or tests Swift packages, Xcode/iOS/macOS apps, or Rust/Tauri desktop binaries.

## 1. SwiftPM & `swift test`

- Inspect logs first to separate cold compile time from test runtime.
- Build tests with `--disable-index-store` (and `--disable-xctest` when using Swift Testing only) to skip unused indexing and harness compilation.
- Cache `.build` with `actions/cache` keyed on runner OS/arch + Xcode/Swift version hash + source/manifest hash. Have shard 1 save on miss and remaining shards restore only; add a lightweight `warm-cache` job on `push` to `main` so new PRs inherit a warm build cache.
- When test execution dominates (e.g., many git-backed or I/O-heavy suites), shard suites across parallel macOS runners using deterministic LPT bin-packing (discovering suites via `swift test --skip-build list` and weighting heavy suites higher). Fail loudly on empty discovery and verify exact suite/test-count parity locally.

## 2. Xcode (`xcodebuild`) & macOS Releases

- Cache SwiftPM checkouts via `-clonedSourcePackagesDirPath .build/spm` keyed on `Package.resolved` (avoid caching full `DerivedData`, which bloats and drifts).
- Run single-pass `xcodebuild ... -enableCodeCoverage NO test` instead of `xcodebuild ... build test` to eliminate a duplicate build pass and unused coverage instrumentation.
- In release packaging scripts, invoke `xcodebuild -showBuildSettings` once and parse the values instead of calling it multiple times per run.
- Cache downloaded release tools (such as Sparkle tools) keyed on pinned version while keeping SHA-256 verification intact.

## 3. Rust & Tauri Desktop Apps

- Add SHA-pinned `Swatinem/rust-cache@v2` for each Rust/Tauri workspace (`core`, `src-tauri`).
- In CI/PR verification workflows only, set `CARGO_PROFILE_RELEASE_LTO=false` and `CARGO_PROFILE_RELEASE_CODEGEN_UNITS=16` to cut multi-minute final link times while leaving `Cargo.toml` and shipped release workflows on full LTO and `codegen-units = 1`.

## 4. Path Scoping & Local Verification

- On multi-platform repos (e.g., macOS + Windows + web), scope PRs so web-only or docs-only edits skip untouched native builds while `push` to `main`, release tags, and workflow edits run every platform. Remember [GOTCHAS.md](GOTCHAS.md) if any platform check is required on `main`.
- When running native Xcode/Swift tests locally on a shared Mac, check any local simulator/build queue first and bound every native command with GNU `timeout`.
