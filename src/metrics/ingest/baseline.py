"""The baseline: all reviewed historical data up to a cut-off date in one CSV file.

`metrics load-baseline` loads it once into an empty database (a fresh instance, the tests, the demo
and the ZAP scan); after that the baseline is frozen and never replaced. The tools that wrote the
file from the old Slack List and spreadsheets were removed once the team worked in the platform
(WM-161); `tests/fixtures/baseline.csv` shows the format.

The file holds the recorded values (UTF-8, comma-separated, dates ISO, decimals with a point).
Derived values (class level and age from the text, target group) are computed again on load,
so the instance lookup tables still apply.
"""

import csv
import hashlib
from datetime import date
from decimal import Decimal
from pathlib import Path

from metrics.ingest.records import ClassAge, SessionRecord, build_record, parse_class_age, to_int, to_text
from metrics.instance import Instance

SOURCE_BASELINE = "baseline"

COLUMNS = [
    "source_key",
    "date",
    "course_name",
    "duration_hours",
    "location",
    "school_type",
    "class_age_text",
    "class_level",
    "age",
    "participants_female",
    "participants_male",
    "participants_total",
    "category",
    "context",
    "session_number",
    "status",
    "instructor",
]


def _date(value: str | None) -> date | None:
    value = (value or "").strip()
    return date.fromisoformat(value) if value and value != "NA" else None


def checksum(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_baseline(path: Path, instance: Instance) -> list[SessionRecord]:
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if reader.fieldnames != COLUMNS:
            raise ValueError(f"{path.name}: not a baseline file (columns {reader.fieldnames})")
        rows = list(reader)
    records = []
    for row in rows:
        text = to_text(row["class_age_text"])
        class_age = (
            parse_class_age(text)
            if text
            else ClassAge(class_level=to_int(row["class_level"]), age=to_int(row["age"]))
        )
        records.append(
            build_record(
                instance,
                source=SOURCE_BASELINE,
                source_key=f"{SOURCE_BASELINE}:{row['source_key']}",
                session_date=_date(row["date"]),
                course_name=to_text(row["course_name"]),
                duration_hours=Decimal(row["duration_hours"]) if row["duration_hours"] else None,
                location=to_text(row["location"]),
                school_type=to_text(row["school_type"]),
                class_age_text=text,
                class_age=class_age,
                participants_female=to_int(row["participants_female"]),
                participants_male=to_int(row["participants_male"]),
                participants_total=to_int(row["participants_total"]),
                category=to_text(row["category"]),
                context=to_text(row["context"]),
                session_number=to_int(row["session_number"]),
                status=to_text(row["status"]),
                instructor=to_text(row["instructor"]),
            )
        )
    return records
