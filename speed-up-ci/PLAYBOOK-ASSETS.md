# Heavy Folder Audit & Sparse Checkout Playbook

Load when tracked files exceed ~25 MB, checkouts take >10 s, or the repository carries images, videos, 3D files, visual baselines, or vendored tools.

## 1. Measure Tracked Weight

Group tracked blobs by top-level folder and file extension:

```sh
git ls-tree -r -l HEAD | awk '{
  size=$4; path=$5;
  n=split(path, p, "/");
  dir=(n>1 ? p[1]"/"p[2] : "(root)");
  bytes[dir]+=size; count[dir]++; total+=size
} END {
  printf "Total: %.1f MB\n", total/1e6;
  for (d in bytes) printf "%8.1f MB  (%4d files)  %s\n", bytes[d]/1e6, count[d], d
}' | sort -rn | head -20
```

## 2. Prefer Sparse Checkouts in CI First

Sparse checkouts cut checkout time by 70–99% with zero deletion risk and keep local visual baselines or documentation intact:

- **Exclusion mode** (keep everything except heavy unused folders):
  ```yaml
  - uses: actions/checkout@v4
    with:
      filter: blob:none
      sparse-checkout-cone-mode: false
      sparse-checkout: |
        /*
        !/docs/screenshots/
        !/e2e/parity/baselines/
  ```
- **Allowlist mode** (for scope, tooling, or release-script jobs):
  ```yaml
  - uses: actions/checkout@v4
    with:
      filter: blob:none
      sparse-checkout: |
        .github
        scripts
  ```
- Always test the exact `sparse-checkout` pattern in a clean local clone and run the job's exact test commands before pushing.

## 3. Prove Zero References Before Deleting Any Tracked File

Check every candidate folder across all six reference surfaces before removing files:

1. **Source & tests:** exact path, basename/stem, and folder prefix via `rg`.
2. **Native project manifests:** `project.pbxproj`, `.xcfilelist`, `Assets.xcassets`, `Copy Bundle Resources`, `Info.plist`, `Cargo.toml`, `tauri.conf.json`.
3. **CI workflows & scripts:** `.github/workflows/*`, `scripts/*`, packaging and hash-verification checks.
4. **Documentation:** markdown links in `README.md`, release notes, and runbooks.
5. **Live database / CMS / public URLs:** verify static public folders (`public/*`) are not referenced by published records or live routes.
6. **Repository policy:** check `.gitignore` and repo rules (e.g., whether committed screenshots are required provenance).

- **Delete in the CI PR only when** files are 100% proven unreferenced scratch, intermediate output, or accidental binaries (such as `.blend` / `.blend1` files or already-gitignored scratch dumps), and add matching `.gitignore` patterns in the same PR so they stay out.
- **Leave intact and report concrete options when** heavy files are actively bundled or doc-linked—for example, when 100% of bundled artwork already exists in external object storage (stream on demand + keep a starter subset vs. pre-compressed offline masters vs. removing superseded legacy originals).
