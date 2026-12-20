# Release checksum and manifest verification

Stable candidates now require all 19 original checksum files. Before immutable
upload, the workflow checks the SHA256SUMS digest and filenames, binds the nine
installer entries to the candidate, and hashes the ten local metadata files.
Partial releases keep their existing path. Only the signed verification mode
downloads and hashes installers.

Live release checks now enforce expiry. The verifier bounds manifest input,
rejects noncanonical signature encoding and malformed JSON, and accepts only
ASCII checksum records separated by LF or CRLF. Signed historical verification
still permits expired archives.

## Verification

Full pytest passed 1,076 tests and 1,575 subtests. Nine tests skipped because
three need private source files and six need PowerShell. The focused suite
passed 70 tests and all eight flag tests passed. The first run found a live
manifest in the scratch directory. Removing it cleared the URL check without
changing the rule.

Local Policy CI passed with 906 unittest cases including the same nine skips.
The public build check, bot-handle gate, actionlint 1.7.12, ShellCheck, flag
manifest check, Gitleaks 8.30.1 and staged diff check passed. Pyright could
not locate PyYAML source in the new workflow test. The test ran with the
workflow's pinned PyYAML 6.0.3.

These commands ran from the repository root. The sandbox isolates the private
checkout as on the public runner.

```sh
python3 -m pytest -q tests/test_release_closure.py tests/test_update_manifest_verifier.py tests/test_release_preflight_diagnostics.py
python3 -m pytest -q tests/test_release_closure.py
python3 -m pytest -q tests/test_brand_literals.py
python3 -m unittest discover -s scripts -p 'test_check_flag_manifest.py' -v
python3 scripts/check_flag_manifest.py
sandbox-exec -p '(version 1)(allow default)(deny file-read* (with errno 2) (subpath "/Users/j/Projects/yueto/yuelink"))' env TZ=UTC python3 -m pytest -q -rs
sandbox-exec -p '(version 1)(allow default)(deny file-read* (with errno 2) (subpath "/Users/j/Projects/yueto/yuelink"))' env TZ=UTC GITHUB_ACTIONS=true scripts/check-policy.sh ci
GITLEAKS_BIN="$(command -v gitleaks)" python3 scripts/gitleaks_scan.py
git diff --cached --check
```

The live read used the same HTTPS settings as Policy CI.

```sh
mkdir -p .lane-local
manifest_url="$(python3 scripts/brand_literals.py URL_UPDATE_MANIFEST)"
curl --fail --location --silent --show-error --proto '=https' --proto-redir '=https' --tlsv1.2 --connect-timeout 5 --max-time 30 --retry 2 --retry-all-errors "$manifest_url" -o .lane-local/update.json
python3 scripts/verify-update-manifest.py .lane-local/update.json
cat > .lane-local/live-sums.py <<'PY'
import concurrent.futures
import json, runpy
from pathlib import Path
closure = runpy.run_path("scripts/verify-release-closure.py")
manifest = json.loads(Path(".lane-local/update.json").read_bytes())
base = closure["_closure_base"](manifest)
url = base + f"YueLink-{manifest['version']}-SHA256SUMS"
entries = closure["_anchored_entries"](manifest, closure["_read_url"](url))
def check(item):
    name, expected = item
    with closure["_open"](base + name + ".sha256") as stream:
        digest = expected.encode()
        raw = stream.read(67)
        if raw not in (digest, digest+b"\n", digest+b"\r\n"):
            raise ValueError("invalid sidecar for "+name)
    return name
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    print("matching public sidecars:", len(list(pool.map(check,entries.items()))))
PY
python3 .lane-local/live-sums.py
rm .lane-local/update.json
```

The signed 1.3.258 root, anchored SHA256SUMS and all 19 public sidecars matched.
No release was published and no installer binaries were downloaded.
