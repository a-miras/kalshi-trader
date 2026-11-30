"""Export the event contracts as JSON Schema files.

Usage (from the repo root)::

    uv run python -m common.schema_export docs/events          # write files
    uv run python -m common.schema_export docs/events --check  # exit 1 if stale

Writes one file per payload model, ``Envelope.json``, and ``index.json`` mapping
each event type to its stream and payload schema. Output is deterministic
(sorted keys, LF line endings), so files are identical on Windows and Linux.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from common.events import EVENT_SPECS, Envelope
from common.money import DECIMAL_PLACES

__all__ = ["generate", "main", "stale_files", "write"]

_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"


def _dump(schema: dict[str, Any]) -> str:
    return json.dumps(schema, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def _envelope_schema() -> dict[str, Any]:
    schema = Envelope[Any].model_json_schema()
    schema["title"] = "Envelope"
    schema["properties"]["type"]["enum"] = sorted(EVENT_SPECS)
    schema["properties"]["payload"] = {
        "description": "Event payload; its schema is given by the event type (see index.json)",
        "type": "object",
    }
    return schema


def generate() -> dict[str, str]:
    """Return ``{file name: JSON text}`` for every schema file."""
    files: dict[str, str] = {}
    payloads = {spec.payload for spec in EVENT_SPECS.values()}
    for model in sorted(payloads, key=lambda m: m.__name__):
        schema = model.model_json_schema()
        schema["$schema"] = _SCHEMA_DIALECT
        files[f"{model.__name__}.json"] = _dump(schema)

    envelope = _envelope_schema()
    envelope["$schema"] = _SCHEMA_DIALECT
    files["Envelope.json"] = _dump(envelope)

    index = {
        "description": (
            "Event types on the Redis Streams bus. Each message is an Envelope whose "
            "payload matches the listed schema. Money, prices and probabilities are "
            f"strings with up to {DECIMAL_PLACES} decimal places."
        ),
        "envelope": "Envelope.json",
        "events": {
            spec.event_type: {
                "stream": spec.stream.value,
                "payload": f"{spec.payload.__name__}.json",
            }
            for spec in EVENT_SPECS.values()
        },
    }
    files["index.json"] = _dump(index)
    return files


def stale_files(out_dir: Path) -> list[str]:
    """Names of files that are missing, different, or no longer generated."""
    expected = generate()
    stale = []
    for name, text in expected.items():
        path = out_dir / name
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            stale.append(name)
    if out_dir.is_dir():
        stale += [p.name for p in out_dir.glob("*.json") if p.name not in expected]
    return sorted(stale)


def write(out_dir: Path) -> list[str]:
    """Write all schema files and delete obsolete ones. Returns the names changed."""
    expected = generate()
    changed = stale_files(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for name in changed:
        path = out_dir / name
        if name in expected:
            with path.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(expected[name])
        else:
            path.unlink()
    return changed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("out_dir", type=Path, help="output directory, e.g. docs/events")
    parser.add_argument("--check", action="store_true", help="only report stale files")
    args = parser.parse_args(argv)

    if args.check:
        stale = stale_files(args.out_dir)
        if stale:
            sys.stderr.write(
                f"Stale event schemas: {', '.join(stale)}. Run `make schemas` and commit.\n"
            )
            return 1
        sys.stdout.write("Event schemas are up to date.\n")
        return 0

    changed = write(args.out_dir)
    sys.stdout.write(
        f"Updated {len(changed)} schema file(s) in {args.out_dir}\n"
        if changed
        else "Event schemas already up to date.\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
