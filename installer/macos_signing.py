#!/usr/bin/env python3
"""macOS signature verdict for a finished macOS installer package (packet 1464).

The macOS counterpart of `windows_signing.py verify`, deliberately smaller: the macOS package's
only Mach-O code is inside the pinned runtime payloads (Python, Git and CORPUSfm.app), which are signed and
notarized ONCE when their revision is built (`build-runtime-payloads.sh`, `app/build-app.sh`)
and are never re-signed per package. So this verb opens the FINISHED archive, proves each payload
is byte-identical to its pin, and records — for every Mach-O inside — whether it carries a
Developer ID signature with the hardened runtime. It writes `macos-signature-map.json`, which the
publisher requires to say `signed: true` and `notarized: true` before a release carrying macOS may be
published. An unsigned development candidate is built and reported honestly; it is never
published.

Runs on a Mac (it uses `codesign`). No credential, keychain or network access is involved.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

CODE_PAYLOAD_PREFIXES = ("cfm-macos-python-", "cfm-macos-git-", "cfm-macos-app-")


class Refusal(RuntimeError):
    pass


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_macho(data: bytes) -> bool:
    return data[:4] in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe",
                        b"\xfe\xed\xfa\xcf", b"\xfe\xed\xfa\xce", b"\xbe\xba\xfe\xca")


def _codesign_facts(path: Path) -> dict:
    run = subprocess.run(["/usr/bin/codesign", "-dv", "--verbose=2", str(path)],
                         capture_output=True, text=True, check=False)
    text = run.stderr + run.stdout
    authorities = [line.split("=", 1)[1] for line in text.splitlines()
                   if line.startswith("Authority=")]
    team = next((line.split("=", 1)[1] for line in text.splitlines()
                 if line.startswith("TeamIdentifier=")), None)
    flags = next((line for line in text.splitlines() if line.startswith("CodeDirectory")), "")
    return {
        "developer_id": bool(authorities) and authorities[0].startswith("Developer ID Application:"),
        "team": None if team in (None, "not set") else team,
        "hardened_runtime": "(runtime)" in flags,
        "adhoc": "Signature=adhoc" in text,
    }


def _check_architectures(pins: dict, names: set, architectures: list) -> None:
    """The package carries exactly a Python, a Git and a CORPUSfm.app payload for each named architecture, no other
    code payload, and a records.json that says so (packet 1464: the macOS package is arm64-only)."""
    files = [e["file"] for e in pins.get("payloads") or []]
    shipped = {n.split("/", 1)[1] for n in names if n.startswith("macos-runtime/cfm-macos-")}
    for name in sorted(shipped | set(files)):
        if "-source-" in name or not name.startswith(CODE_PAYLOAD_PREFIXES):
            continue
        if not any(f"-{a}-" in name for a in architectures):
            raise Refusal(f"{name} is for an architecture this package does not ship ({' '.join(architectures)})")
    for arch in architectures:
        for prefix in CODE_PAYLOAD_PREFIXES:
            if not any(f.startswith(prefix) and f"-{arch}-" in f for f in files):
                raise Refusal(f"records.json names no {prefix.rstrip('-')} payload for {arch}")
    if pins.get("package_architectures") != list(architectures):
        raise Refusal(f"records.json package_architectures is {pins.get('package_architectures')!r}, "
                      f"expected {list(architectures)!r}")


def verify(package: Path, report: Path, architectures: list | None = None) -> dict:
    with zipfile.ZipFile(package) as outer:
        runtime = zipfile.ZipFile(io.BytesIO(outer.read("installer-runtime.zip")))
    names = set(runtime.namelist())
    if "macos-runtime/records.json" not in names:
        raise Refusal("the macOS package carries no macos-runtime/records.json")
    pins = json.loads(runtime.read("macos-runtime/records.json"))
    if architectures:
        _check_architectures(pins, names, architectures)
    payloads = []
    all_signed = True
    with tempfile.TemporaryDirectory(prefix="cfm-macsig-") as scratch:
        for entry in pins.get("payloads") or []:
            member = f"macos-runtime/{entry['file']}"
            if member not in names:
                raise Refusal(f"{member} is pinned but absent from the package")
            data = runtime.read(member)
            if len(data) != int(entry["size"]) or _sha256(data) != entry["sha256"]:
                raise Refusal(f"{member} does not match its pin")
            facts = {"file": entry["file"], "sha256": entry["sha256"], "code": []}
            if entry["file"].startswith(CODE_PAYLOAD_PREFIXES) and "-source-" not in entry["file"]:
                root = Path(scratch, entry["file"])
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
                    tar.extractall(root, filter="data")
                for path in sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink()):
                    head = path.read_bytes()[:4]
                    if not _is_macho(head):
                        continue
                    signature = _codesign_facts(path)
                    ok = signature["developer_id"] and signature["hardened_runtime"]
                    all_signed = all_signed and ok
                    facts["code"].append({"path": path.relative_to(root).as_posix(), **signature})
            payloads.append(facts)
    result = {
        "schema_version": 1,
        "package": package.name,
        "package_sha256": _sha256(package.read_bytes()),
        "revision": pins.get("revision"),
        "architectures": pins.get("package_architectures"),
        "signed": bool(all_signed and pins.get("signed") is True),
        "notarized": bool(all_signed and pins.get("notarized") is True),
        "payloads": payloads,
    }
    report.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="verb", required=True)
    v = sub.add_parser("verify")
    v.add_argument("--package", required=True)
    v.add_argument("--report", required=True)
    v.add_argument("--architectures", default="",
                   help="space-separated architectures the package must carry exactly (e.g. arm64)")
    args = parser.parse_args(argv)
    try:
        result = verify(Path(args.package), Path(args.report), args.architectures.split() or None)
    except Refusal as exc:
        print(f"macos_signing: refused: {exc}", file=sys.stderr)
        return 2
    code = sum(len(p["code"]) for p in result["payloads"])
    print(f"macOS payloads verified against pins ({code} Mach-O files, "
          f"architectures {' '.join(result['architectures'] or ['unrecorded'])}): "
          f"signed={str(result['signed']).lower()} notarized={str(result['notarized']).lower()}")
    if not result["signed"]:
        print("macOS package is an UNSIGNED development candidate; the publisher will refuse it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
