"""Compare local manifest and .app metadata without authenticating or running either.

Usage: python3 scripts/lib/macos_system_floor.py MANIFEST APP
This diagnostic checks for the declared executable but does not inspect Mach-O.
"""

import json
import plistlib
import runpy
import sys
from pathlib import Path
from xml.etree import ElementTree
from xml.parsers.expat import ExpatError

VERIFIER = runpy.run_path(str(Path(__file__).resolve().parents[1] / "verify-update-manifest.py"))


class _UniqueDict(dict):
    def __setitem__(self, key, value):
        if key in self:
            raise ValueError("duplicate plist key")
        super().__setitem__(key, value)


def _manifest_floor(path: Path) -> object:
    try:
        if not path.is_file():
            raise OSError
        raw = VERIFIER["read_manifest_bytes"](path)
        manifest = VERIFIER["decode_manifest"](raw)
    except OSError as exc:
        raise ValueError("cannot read manifest input") from exc
    except ValueError as exc:
        raise ValueError("invalid manifest JSON") from exc
    try:
        return manifest["platforms"]["macos-universal"]["minimumSystemVersion"]
    except (KeyError, TypeError) as exc:
        raise ValueError("missing macOS manifest floor") from exc


def _bundle_floor(app: Path) -> object:
    contents = app / "Contents"
    path = contents / "Info.plist"
    try:
        if not path.is_file():
            raise OSError
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError("cannot read Info.plist") from exc
    try:
        info = plistlib.loads(raw, dict_type=_UniqueDict)
        if not isinstance(info, dict):
            raise TypeError("expected a plist dictionary")
        # plistlib silently takes the last object in a multi-root XML plist.
        if not raw.startswith(b"bplist00"):
            root = ElementTree.fromstring(raw)
            if root.tag != "plist" or len(root) != 1 or root[0].tag != "dict":
                raise ValueError("expected one plist dictionary")
    except (
        ValueError,
        TypeError,
        LookupError,
        OverflowError,
        RecursionError,
        AttributeError,
        ExpatError,
        ElementTree.ParseError,
        plistlib.InvalidFileException,
    ) as exc:
        raise ValueError("invalid Info.plist") from exc
    if "LSMinimumSystemVersion" not in info:
        raise ValueError("missing LSMinimumSystemVersion")
    name = info.get("CFBundleExecutable")
    if (
        not isinstance(name, str)
        or not name.strip()
        or name in (".", "..")
        or "/" in name
        or "\0" in name
    ):
        raise ValueError("invalid CFBundleExecutable")
    try:
        if not (contents / "MacOS" / name).is_file():
            raise OSError
    except OSError as exc:
        raise ValueError("missing app binary") from exc
    return info["LSMinimumSystemVersion"]


def diagnose(manifest: Path, app: Path) -> dict:
    """Report the plist version relative to the advertised floor."""
    try:
        advertised = _manifest_floor(manifest)
        expected = VERIFIER["macos_version"](advertised)
        declared = _bundle_floor(app)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    try:
        actual = VERIFIER["macos_version"](declared)
    except ValueError:
        return {"ok": False, "error": "invalid LSMinimumSystemVersion"}
    relation = "equal"
    if actual != expected:
        relation = "lower" if actual < expected else "higher"
    return {
        "ok": actual == expected,
        "manifestMinimum": advertised,
        "plistMinimum": declared,
        "plistComparedToManifest": relation,
    }


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    report = diagnose(Path(sys.argv[1]), Path(sys.argv[2]))
    print(json.dumps(report, sort_keys=True, separators=(",", ":")))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
