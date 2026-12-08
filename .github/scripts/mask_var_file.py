#!/usr/bin/env python3
"""Register the values of var/<stage>-var.yml as masks in GitHub Actions.

After this runs, any later log line that contains one of the values shows ***
instead. It is a safety net for an accidental print, not a reason to print.

    python3 .github/scripts/mask_var_file.py var/dev-var.yml

The script writes one `::add-mask::` workflow command per value to stdout, which
the runner consumes and hides. It never writes a value anywhere else. Progress
goes to stderr as counts only.

What is NOT masked, so logs stay readable and console links keep working:
  * keys listed under var_file_public_keys in deploy-config.json (DEP_NAME, ...)
  * values shorter than MIN_LENGTH characters
  * booleans, null and plain numbers (this covers the AWS account ID)
  * AWS region names

Limits: a mask only matches the exact text. Encoded forms of a value (base64,
URL-encoded, JSON-escaped) are not caught.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys

DEFAULT_CONFIG = os.path.join(os.path.dirname(os.path.abspath(__file__)), "deploy-config.json")
MIN_LENGTH = 8

_KEY_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*)\s*:(?:\s+(.*))?$")
_NUMBER = re.compile(r"^[+-]?\d+(\.\d+)?$")
_REGION = re.compile(r"^[a-z]{2}(-gov|-iso[a-z]?)?-[a-z]+-\d$")
_NOT_SECRET_WORDS = {"true", "false", "yes", "no", "on", "off", "null", "none", "~"}
_BLOCK_MARKERS = {"|", ">", "|-", ">-", "|+", ">+"}


def _unquote(raw: str) -> str:
    """Return the scalar a YAML value line holds, without quotes or a trailing comment."""
    raw = raw.strip()
    if not raw:
        return ""
    if raw[0] in ("'", '"'):
        end = raw.find(raw[0], 1)
        return raw[1:end] if end > 0 else raw[1:]
    comment = raw.find(" #")
    if comment >= 0:
        raw = raw[:comment]
    return "" if raw.startswith("#") else raw.strip()


def read_values(text: str) -> list[tuple[str, str]]:
    """Return (key, value) pairs. Multi-line values and lists give one pair per line."""
    pairs: list[tuple[str, str]] = []
    current_key = None
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indented = line[0] in (" ", "\t")
        if not indented:
            match = _KEY_LINE.match(line.rstrip())
            if not match:
                current_key = None
                continue
            current_key = match.group(1)
            raw = (match.group(2) or "").strip()
            if raw in _BLOCK_MARKERS:
                continue
            value = _unquote(raw)
            if value:
                pairs.append((current_key, value))
        elif current_key:
            item = line.strip()
            if item.startswith("- "):
                item = item[2:]
            # a nested "name: value" line: keep only the value
            nested = _KEY_LINE.match(item)
            if nested and nested.group(2) is not None:
                item = nested.group(2)
            value = _unquote(item)
            if value:
                pairs.append((current_key, value))
    return pairs


def should_mask(value: str) -> bool:
    if len(value) < MIN_LENGTH:
        return False
    if value.lower() in _NOT_SECRET_WORDS:
        return False
    if _NUMBER.match(value) or _REGION.match(value):
        return False
    return True


def values_to_mask(text: str, public_keys: set[str]) -> tuple[list[str], dict]:
    """Return the values to mask plus counts for the log."""
    masks: list[str] = []
    stats = {"keys_seen": set(), "keys_masked": set(), "skipped_public": 0, "skipped_plain": 0}
    for key, value in read_values(text):
        stats["keys_seen"].add(key)
        if key in public_keys:
            stats["skipped_public"] += 1
            continue
        candidates = [value]
        if "," in value:
            candidates += [part.strip() for part in value.split(",")]
        for candidate in candidates:
            if should_mask(candidate):
                if candidate not in masks:
                    masks.append(candidate)
                stats["keys_masked"].add(key)
            else:
                stats["skipped_plain"] += 1
    return masks, stats


def escape_command_data(value: str) -> str:
    """Escape a value for a workflow command, as the Actions toolkit does."""
    return value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("var_file")
    parser.add_argument("--config", default=DEFAULT_CONFIG)
    args = parser.parse_args(argv)

    with open(args.config, encoding="utf-8") as handle:
        public_keys = set(json.load(handle).get("var_file_public_keys", []))
    with open(args.var_file, encoding="utf-8", errors="replace") as handle:
        text = handle.read()

    masks, stats = values_to_mask(text, public_keys)
    for value in masks:
        sys.stdout.write(f"::add-mask::{escape_command_data(value)}\n")
    sys.stdout.flush()
    print(
        f"mask_var_file: registered {len(masks)} mask(s) from {len(stats['keys_masked'])} of "
        f"{len(stats['keys_seen'])} key(s). Not masked: {stats['skipped_public']} public key value(s), "
        f"{stats['skipped_plain']} short, boolean, numeric or region value(s).",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
