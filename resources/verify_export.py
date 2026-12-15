#!/usr/bin/env python3
"""Independent reopened-file verification without modifying the original preflight.

Usage: python verify_export.py <requirements.json> <output_dir>
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from artwork_requirements import load_requirements
from artwork_inspect import inspect_artifact, sha256
from export_artwork import build_checks, json_write


def stable_measurements(value):
    """Remove output-location annotations, never physical/content measurements."""
    if isinstance(value, dict):
        return {key: stable_measurements(item) for key, item in value.items() if key != "preview_file"}
    if isinstance(value, list):
        return [stable_measurements(item) for item in value]
    return value


def differences(path, expected, actual, output, limit=100):
    if len(output) >= limit:
        return
    if type(expected) is not type(actual) and not (isinstance(expected, (int, float)) and isinstance(actual, (int, float))):
        output.append({"path": path, "expected_from_actual_file": actual, "reported": expected})
    elif isinstance(expected, dict):
        for key in sorted(set(expected) | set(actual)):
            if key not in expected:
                output.append({"path": f"{path}.{key}", "expected_from_actual_file": actual[key], "reported": "<missing>"})
            elif key not in actual:
                output.append({"path": f"{path}.{key}", "expected_from_actual_file": "<missing>", "reported": expected[key]})
            else:
                differences(f"{path}.{key}", expected[key], actual[key], output, limit)
    elif isinstance(expected, list):
        if len(expected) != len(actual):
            output.append({"path": path + ".length", "expected_from_actual_file": len(actual), "reported": len(expected)})
        for index, (left, right) in enumerate(zip(expected, actual)):
            differences(f"{path}[{index}]", left, right, output, limit)
    elif expected != actual:
        output.append({"path": path, "expected_from_actual_file": actual, "reported": expected})


def verify(requirements_path, output_dir):
    output_dir = Path(output_dir)
    requirements = load_requirements(requirements_path)
    preflight_path = output_dir / "preflight.json"
    preflight = json.loads(preflight_path.read_text(encoding="utf-8-sig"))
    target = output_dir / requirements["file_name"]
    mismatches = []
    if not target.is_file():
        measured = {"container": requirements["format"], "readable": False, "decode_ok": False,
                    "render": {"status": "fail", "pass": False}, "errors": ["target file missing"]}
    else:
        measured = inspect_artifact(target, requirements["format"], preview_path=None)
    expected_measurements = stable_measurements(measured)
    reported_measurements = stable_measurements(preflight.get("independent_measurements"))
    differences("independent_measurements", reported_measurements, expected_measurements, mismatches)
    reported_artifact = preflight.get("artifact", {})
    actual_artifact = {"file_name": target.name, "bytes": target.stat().st_size if target.is_file() else 0,
                       "sha256": sha256(target) if target.is_file() else None}
    differences("artifact", reported_artifact, actual_artifact, mismatches)
    source = preflight.get("source_geometry_metrics")
    if isinstance(source, dict):
        recomputed_checks = build_checks(requirements, measured, source, target)
        differences("checks", preflight.get("checks"), recomputed_checks, mismatches)
        technical = all(item["pass"] is True for item in recomputed_checks.values())
    else:
        recomputed_checks = None
        technical = False
        mismatches.append({"path": "source_geometry_metrics", "expected_from_actual_file": "required for independent check reconstruction", "reported": source})
    expected_all_pass = technical and all(item.get("pass") is True for item in (recomputed_checks or {}).values())
    if preflight.get("all_pass") != expected_all_pass:
        mismatches.append({"path": "all_pass", "expected_from_actual_file": expected_all_pass, "reported": preflight.get("all_pass")})
    if preflight.get("technical_all_pass") != expected_all_pass:
        mismatches.append({"path": "technical_all_pass", "expected_from_actual_file": expected_all_pass, "reported": preflight.get("technical_all_pass")})
    report = {
        "schema_version": "1.0", "verification_pass": not mismatches,
        "all_pass": not mismatches and expected_all_pass, "technical_all_pass": expected_all_pass,
        "artifact_was_modified_or_fake": reported_artifact.get("sha256") != actual_artifact["sha256"],
        "actual_artifact": actual_artifact, "reopened_measurements": measured,
        "recomputed_checks": recomputed_checks, "mismatch_count": len(mismatches), "mismatches": mismatches,
        "method": "requirements normalized again; target reopened; measurements and checks recomputed; original preflight not edited",
        "visual_review": {"status": "pending", "confirmed": False},
        "limitations": ["Ghostscript-unavailable EPS rendering remains non_pass, not skipped-as-pass.",
                        "A consistency check is not cryptographic protection against collusive modification of all reports and files."],
    }
    json_write(output_dir / "verify.json", report)
    return 0 if report["all_pass"] else 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2:
        print("usage: python verify_export.py <requirements.json> <output_dir>", file=sys.stderr)
        return 2
    try:
        return verify(argv[0], argv[1])
    except Exception as exc:
        print(f"verify_export: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
