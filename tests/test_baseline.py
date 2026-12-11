from pathlib import Path

import pytest

from metrics.ingest.baseline import SOURCE_BASELINE, checksum, read_baseline

FIXTURES = Path(__file__).parent / "fixtures"


def test_read_baseline(instance):
    records = read_baseline(FIXTURES / "baseline.csv", instance)
    assert len(records) == 9
    assert {r.source for r in records} == {SOURCE_BASELINE}
    assert all(r.source_key.startswith(f"{SOURCE_BASELINE}:") for r in records)
    first = min(records, key=lambda r: (r.date, r.source_key))
    assert (first.location, first.class_level, first.age, first.participants_total) == (
        "Grundschule Musterstadt",
        3,
        8,
        18,
    )
    assert str(first.duration_hours) == "2"
    # Class and age are parsed again from the recorded text, the target group derived on load.
    parsed = [r for r in records if r.class_age_text]
    assert parsed and all(r.class_level is not None or r.age is not None or r.age_band for r in parsed)


def test_checksum_is_the_file_sha256(tmp_path):
    path = tmp_path / "a.csv"
    path.write_bytes(b"abc")
    assert checksum(path) == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_read_baseline_rejects_other_files(instance):
    with pytest.raises(ValueError, match="not a baseline file"):
        read_baseline(Path(__file__).parent.parent / "instance.example" / "seeds" / "locations.csv", instance)
