"""Compare two local updater manifests without downloading or authenticating assets."""

import re
import runpy
import sys
from pathlib import Path

if __package__:
    from . import release_drift
else:
    import release_drift


CHECK = "release_manifest_diff"
# Share the signed verifier's matrix and version grammar with unsigned candidates.
VERIFIER = runpy.run_path(str(Path(__file__).with_name("verify-update-manifest.py")))
ARTIFACTS: dict[str, str] = VERIFIER["EXPECTED_PLATFORM_ARTIFACTS"]


def valid_digest(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def read(path: Path, side: str, issues: list[str]) -> dict | None:
    try:
        if not path.is_file():
            issues.append(f"{side}.unreadable")
            return None
        with path.open("rb") as stream:
            return release_drift.read_manifest(stream)
    except OSError:
        issues.append(f"{side}.unreadable")
    except (ValueError, RecursionError):
        issues.append(f"{side}.invalid_manifest")
    return None


def version_of(doc: dict, side: str, issues: list[str]) -> tuple[int, int, int] | None:
    try:
        return VERIFIER["_stable_version"](doc.get("version"))
    except ValueError:
        issues.append(f"{side}.invalid_version")
        return None


def assets_of(
    doc: dict, version: str | None, side: str, issues: list[str]
) -> dict[str, str | None] | None:
    """Keep reviewed names for the set diff, even when their digest is invalid."""
    platforms = doc.get("platforms")
    if not isinstance(platforms, dict):
        issues.append(f"{side}.invalid_platforms")
        return None
    if platforms.keys() - ARTIFACTS.keys():
        issues.append(f"{side}.unexpected_platforms")
    assets: dict[str, str | None] = {}
    for name, suffix in ARTIFACTS.items():
        label = f"{side}.{name}"
        if name not in platforms:
            issues.append(f"{label}.missing_asset")
            continue
        asset = platforms[name]
        assets[name] = None
        if not isinstance(asset, dict):
            issues.append(f"{label}.invalid_asset")
            continue
        if version is not None:
            expected = f"https://{VERIFIER['ASSET_HOST']}/v{version}/YueLink-{version}-{suffix}"
            if asset.get("url") != expected:
                issues.append(f"{label}.invalid_url")
        if "sha256" not in asset:
            issues.append(f"{label}.missing_sha256")
        elif not valid_digest(asset["sha256"]):
            issues.append(f"{label}.invalid_sha256")
        else:
            assets[name] = asset["sha256"]
    return assets


def compare(baseline: dict, candidate: dict, issues: list[str]) -> dict:
    old = version_of(baseline, "baseline", issues)
    new = version_of(candidate, "candidate", issues)
    if old is not None and new is not None and new <= old:
        issues.append("version_regression" if new < old else "version_unchanged")

    # Historical roots predate the aggregate digest. Once present, keep it.
    for side, doc in (("baseline", baseline), ("candidate", candidate)):
        if "sha256SumsSha256" in doc and not valid_digest(doc["sha256SumsSha256"]):
            issues.append(f"{side}.invalid_sums_sha256")
    if "sha256SumsSha256" in baseline and "sha256SumsSha256" not in candidate:
        issues.append("candidate.missing_sums_sha256")

    before_version = baseline["version"] if old is not None else None
    after_version = candidate["version"] if new is not None else None
    result = {"baseline_version": before_version, "candidate_version": after_version}
    before = assets_of(baseline, before_version, "baseline", issues)
    after = assets_of(candidate, after_version, "candidate", issues)
    if before is not None and after is not None:
        common = sorted(before.keys() & after.keys())
        comparable = [k for k in common if before[k] and after[k]]
        result.update(
            added=sorted(after.keys() - before.keys()),
            removed=sorted(before.keys() - after.keys()),
            changed=[k for k in comparable if before[k] != after[k]],
            unchanged=[k for k in comparable if before[k] == after[k]],
        )
    return result


def main() -> int:
    parser = release_drift.ReleaseParser(description=__doc__)
    parser.add_argument("baseline", type=Path, help="previous update.json")
    parser.add_argument("candidate", type=Path, help="proposed update.json")
    args = parser.parse_cli(CHECK)
    if isinstance(args, int):
        return args

    issues: list[str] = []
    baseline = read(args.baseline, "baseline", issues)
    candidate = read(args.candidate, "candidate", issues)
    details = {}
    if baseline is not None and candidate is not None:
        details = compare(baseline, candidate, issues)
    code = int(bool(issues))
    if args.json:
        return release_drift.diagnostic(CHECK, code, *issues, **details)
    if details:
        print(
            f"{details['baseline_version'] or '?'} -> {details['candidate_version'] or '?'}"
        )
        for key in ("added", "removed", "changed", "unchanged"):
            if key in details:
                print(f"{key}: {', '.join(details[key]) or '-'}")
    for issue in sorted(issues):
        print(issue, file=sys.stderr)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
