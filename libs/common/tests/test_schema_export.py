"""JSON Schema export (WP0.2 acceptance test): checked-in schemas must match the code."""

import json
from pathlib import Path

import pytest

from common.events import EVENT_SPECS
from common.schema_export import generate, main, stale_files, write

REPO_ROOT = Path(__file__).resolve().parents[3]
EVENTS_DIR = REPO_ROOT / "docs" / "events"


def test_checked_in_schemas_are_up_to_date() -> None:
    stale = stale_files(EVENTS_DIR)
    assert not stale, f"run `make schemas` and commit: {stale}"


def test_index_lists_every_event_type() -> None:
    index = json.loads(generate()["index.json"])
    assert set(index["events"]) == set(EVENT_SPECS)
    for entry in index["events"].values():
        assert entry["payload"] in generate()


def test_every_file_is_valid_json_schema_with_lf_endings() -> None:
    for name, text in generate().items():
        assert "\r" not in text
        assert text.endswith("\n")
        data = json.loads(text)
        if name != "index.json":
            assert data["$schema"] == "https://json-schema.org/draft/2020-12/schema"
            assert data["type"] == "object"


def test_money_fields_are_strings_in_schema() -> None:
    fill = json.loads(generate()["Fill.json"])
    assert fill["properties"]["fee"]["type"] == "string"
    assert fill["properties"]["price"]["type"] == "string"
    assert fill["additionalProperties"] is False


def test_envelope_schema_lists_event_types() -> None:
    envelope = json.loads(generate()["Envelope.json"])
    assert envelope["properties"]["type"]["enum"] == sorted(EVENT_SPECS)
    assert set(envelope["required"]) == {
        "id", "type", "ts", "source", "mode", "correlation_id", "payload",
    }  # fmt: skip


def test_generation_is_deterministic() -> None:
    assert generate() == generate()


def test_write_and_check_round_trip(tmp_path: Path) -> None:
    out = tmp_path / "events"
    assert main([str(out), "--check"]) == 1  # nothing written yet
    assert main([str(out)]) == 0
    assert main([str(out), "--check"]) == 0
    assert write(out) == []  # second write changes nothing


def test_obsolete_files_are_reported_and_removed(tmp_path: Path) -> None:
    write(tmp_path)
    (tmp_path / "Removed.json").write_text("{}", encoding="utf-8")
    assert stale_files(tmp_path) == ["Removed.json"]
    write(tmp_path)
    assert not (tmp_path / "Removed.json").exists()


@pytest.mark.parametrize("name", ["Book.json", "Envelope.json", "index.json"])
def test_written_files_have_lf_line_endings(tmp_path: Path, name: str) -> None:
    write(tmp_path)
    assert b"\r\n" not in (tmp_path / name).read_bytes()
