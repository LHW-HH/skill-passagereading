#!/usr/bin/env python3
"""Validate an actual case result against case.json and optional parsed evidence.

This checker does not create or infer answers. It verifies required contract fields,
case identity, honest run-state fields, evidence locations, and parsed block links.
Exit 0 means the structural checks passed; it is not a scientific correctness score.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Sequence

ALLOWED_STATUSES = {"success", "partial", "unresolved", "failed", "refused"}
CONTRACT_METADATA_KEYS = {"$schema", "$id", "title", "description", "type", "required", "additionalProperties"}
SECRET_PATTERNS = [
    re.compile(r"asp_[a-fA-F0-9]{20,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/-]{20,}", re.IGNORECASE),
]


def load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"File not found: {path}") from exc
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read JSON {path}: {exc}") from exc


def field_paths(contract: Any, prefix: tuple[str, ...] = ()) -> list[tuple[str, ...]]:
    """Return field paths for common output_contract shapes.

    JSON Schema properties, {fields: ...}, lists of field descriptors, and plain
    field mappings are supported. Unknown leaf descriptors remain one field.
    """
    if contract is None:
        return []
    if isinstance(contract, list):
        paths: list[tuple[str, ...]] = []
        for item in contract:
            if isinstance(item, str):
                paths.append((*prefix, item))
            elif isinstance(item, dict):
                name = item.get("name") or item.get("key") or item.get("id")
                if not isinstance(name, str) or not name:
                    raise ValueError(f"Contract list item lacks a field name: {item!r}")
                paths.append((*prefix, name))
                nested = item.get("fields") or item.get("properties")
                if nested is not None:
                    paths.extend(field_paths(nested, (*prefix, name)))
            else:
                raise ValueError(f"Unsupported contract list item: {item!r}")
        return paths
    if not isinstance(contract, dict):
        if isinstance(contract, str):
            return [(*prefix, contract)] if not prefix else [prefix]
        raise ValueError(f"Unsupported output_contract value: {type(contract).__name__}")

    if "properties" in contract:
        properties = contract["properties"]
        if not isinstance(properties, dict):
            raise ValueError("output_contract.properties must be an object")
        paths = []
        for name, descriptor in properties.items():
            path = (*prefix, name)
            paths.append(path)
            if isinstance(descriptor, dict) and "properties" in descriptor:
                paths.extend(field_paths(descriptor["properties"], path))
        return paths
    if "fields" in contract:
        return field_paths(contract["fields"], prefix)

    paths = []
    for name, descriptor in contract.items():
        if name in CONTRACT_METADATA_KEYS:
            continue
        path = (*prefix, name)
        paths.append(path)
        if isinstance(descriptor, dict) and ("fields" in descriptor or "properties" in descriptor):
            paths.extend(field_paths(descriptor, path))
    return paths


def value_at(result: dict, path: tuple[str, ...]) -> tuple[bool, Any]:
    current: Any = result
    for key in path:
        if not isinstance(current, dict) or key not in current:
            return False, None
        current = current[key]
    return True, current


def validate_contract(result: dict, contract: Any) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    if contract is None:
        warnings.append("case.json has no output_contract; only general integrity fields were checked")
        return errors, warnings
    paths = field_paths(contract)
    if not paths:
        warnings.append("output_contract contains no recognizable fields; inspect it manually")
    for path in paths:
        present, value = value_at(result, path)
        label = ".".join(path)
        if not present:
            errors.append(f"missing output_contract field: {label}")
        elif value is None or (isinstance(value, str) and not value.strip()):
            errors.append(f"empty output_contract field: {label}")
    return errors, warnings


def validate_sources(result: dict, parsed: dict | None) -> list[str]:
    errors: list[str] = []
    sources = result.get("sources")
    status = result.get("status")
    if not isinstance(sources, list):
        return ["sources must be a list of evidence/source objects"]
    if status in {"success", "partial"} and not sources:
        errors.append("sources must not be empty for success or partial results")
    block_lookup = {block.get("id"): block for block in parsed.get("blocks", [])} if parsed else {}
    for index, source in enumerate(sources):
        label = f"sources[{index}]"
        if not isinstance(source, dict):
            errors.append(f"{label} must be an object")
            continue
        has_location = any(key in source for key in ("page", "pages", "block_id", "path", "artifact"))
        if not has_location:
            errors.append(f"{label} lacks page, block_id, path, or artifact")
        if "page" in source and (not isinstance(source["page"], int) or source["page"] < 1):
            errors.append(f"{label}.page must be a positive integer")
        block_id = source.get("block_id")
        if block_id is not None:
            if not parsed:
                continue
            block = block_lookup.get(block_id)
            if block is None:
                errors.append(f"{label}.block_id not found in parsed document: {block_id}")
            elif "page" in source and block.get("page") != source["page"]:
                errors.append(f"{label} page does not match parsed block {block_id}")
    return errors


def scan_secrets(result: dict) -> list[str]:
    text = json.dumps(result, ensure_ascii=False)
    return [f"possible credential material matched {pattern.pattern}" for pattern in SECRET_PATTERNS
            if pattern.search(text)]


def validate(case: dict, result: dict, parsed: dict | None) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    case_id = case.get("case_id", case.get("id"))
    if case_id is None:
        errors.append("case.json has neither case_id nor id")
    elif result.get("case_id") != case_id:
        errors.append(f"case_id mismatch: expected {case_id!r}, got {result.get('case_id')!r}")
    if result.get("example") is True:
        errors.append("an illustrative example cannot be submitted as an actual case result")
    status = result.get("status")
    if status not in ALLOWED_STATUSES:
        errors.append(f"status must be one of {sorted(ALLOWED_STATUSES)}")
    contract_errors, contract_warnings = validate_contract(result, case.get("output_contract"))
    errors.extend(contract_errors)
    warnings.extend(contract_warnings)
    errors.extend(validate_sources(result, parsed))
    uncertainty_key = "uncertainties" if "uncertainties" in result else "uncertainty" if "uncertainty" in result else None
    if uncertainty_key is None:
        errors.append("missing uncertainty or uncertainties field")
    elif not isinstance(result[uncertainty_key], (list, str, dict)):
        errors.append(f"{uncertainty_key} must be a list, string, or object")
    if status in {"partial", "unresolved", "failed"}:
        value = result.get(uncertainty_key) if uncertainty_key else None
        if not value:
            errors.append(f"status {status} requires a non-empty uncertainty explanation")
    if "change_records" not in result or not isinstance(result["change_records"], list):
        errors.append("change_records must be a list (use an empty list only if no changes were made)")
    if "artifacts" not in result or not isinstance(result["artifacts"], list):
        errors.append("artifacts must be a list of actual output files")
    if parsed:
        source_hash = parsed.get("source", {}).get("sha256")
        result_hash = result.get("source_pdf", {}).get("sha256") if isinstance(result.get("source_pdf"), dict) else None
        if source_hash and not result_hash:
            errors.append("source_pdf.sha256 is required when --parsed is supplied")
        elif source_hash and result_hash and source_hash != result_hash:
            errors.append("source_pdf.sha256 does not match parsed document")
    errors.extend(scan_secrets(result))
    return errors, warnings


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", required=True, type=Path, help="Actual case.json")
    parser.add_argument("--result", required=True, type=Path, help="Actual result.json to validate")
    parser.add_argument("--parsed", type=Path, help="Optional parsed document.json for evidence checks")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        case = load_json(args.case)
        result = load_json(args.result)
        parsed = load_json(args.parsed) if args.parsed else None
        if not isinstance(case, dict) or not isinstance(result, dict):
            raise ValueError("case and result must be JSON objects")
        if parsed is not None and not isinstance(parsed, dict):
            raise ValueError("parsed document must be a JSON object")
        errors, warnings = validate(case, result, parsed)
    except ValueError as exc:
        print(json.dumps({"valid": False, "errors": [str(exc)], "warnings": []}, ensure_ascii=False, indent=2))
        return 2
    report = {"valid": not errors, "errors": errors, "warnings": warnings,
              "note": "Structural validation only; scientific correctness still requires source inspection."}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
