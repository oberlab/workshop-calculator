"""Command line: `metrics load-baseline`, `sync-instructors`, `hash-password`, `scheduler`, `hints`,
`fake-calendar`, `fake-kimai`, `kimai-check`, `demo-data`."""

import argparse
import getpass
import sys
from collections import Counter
from datetime import date
from pathlib import Path

from metrics import hints, scheduler
from metrics.auth import hash_password
from metrics.config import get_settings
from metrics.db import get_sessionmaker
from metrics.ingest import store
from metrics.ingest.baseline import SOURCE_BASELINE, checksum, read_baseline
from metrics.ingest.instructors import sync_instructors
from metrics.ingest.records import SessionRecord
from metrics.instance import get_instance


def _print_warnings(records: list[SessionRecord]) -> None:
    warnings = Counter(w for record in records for w in record.warnings)
    if warnings:
        print("\nWarnings (rows affected):")
        for warning, count in sorted(warnings.items()):
            print(f"  {warning} ({count})")


def _print_summary(sources: tuple[str, ...]) -> None:
    with get_sessionmaker()() as session:
        result = store.summary(session, sources)
    print("\nSessions per year and status:")
    for (year, status), count in sorted(
        result["per_year_and_status"].items(), key=lambda x: (x[0][0] or 0, x[0][1] or "")
    ):
        print(f"  {year}  {status or '-':<14} {count}")
    print("Sessions per target group:")
    for group, count in sorted(result["per_target_group"].items()):
        print(f"  {group:<36} {count}")


def load_baseline_file(args: argparse.Namespace) -> None:
    path = Path(args.csv)
    sha256 = checksum(path)
    if args.sha256 and args.sha256 != sha256:
        sys.exit(f"Checksum does not match: expected {args.sha256}, file has {sha256}.")
    instance = get_instance()
    records = read_baseline(path, instance)
    try:
        with get_sessionmaker()() as session, session.begin():
            store.load_baseline(session, records, instance, args.version, sha256)
    except store.BaselineFrozen as error:
        sys.exit(str(error))
    print(f"Baseline {args.version} loaded and frozen: {len(records)} rows, sha256 {sha256}")
    _print_warnings(records)
    _print_summary((SOURCE_BASELINE,))


def sync_instructor_profiles(args: argparse.Namespace) -> None:
    token = get_settings().slack_bot_token
    if not token:
        sys.exit("SLACK_BOT_TOKEN must be set.")
    with get_sessionmaker()() as session, session.begin():
        people, pictures = sync_instructors(session, token, names=not args.pictures_only)
    print(f"{people} instructors updated, {pictures} with a profile picture.")


def print_password_hash(args: argparse.Namespace) -> None:
    password = getpass.getpass("Team password: ")
    if len(password) < 10:
        sys.exit("Use at least 10 characters.")
    if getpass.getpass("Repeat: ") != password:
        sys.exit("The passwords do not match.")
    print(f"TEAM_PASSWORD_HASH={hash_password(password)}")


def fake_calendar(args: argparse.Namespace) -> None:
    from metrics import caldav_fake

    caldav_fake.main(["--host", args.host, "--port", str(args.port)])


def fake_kimai(args: argparse.Namespace) -> None:
    from metrics import kimai_fake

    argv = ["--host", args.host, "--port", str(args.port)]
    if args.today:
        argv += ["--today", args.today.isoformat()]
    if args.eingeschraenkt:
        argv.append("--eingeschraenkt")
    kimai_fake.main(argv)


def kimai_check(args: argparse.Namespace) -> None:
    """Read Kimai's users and the app's people and print the matching and what the endpoints answer.
    GET requests only; the database is only read. Names and e-mails go to the terminal, never a log."""
    from metrics import kimai

    client = kimai.client()
    if client is None:
        sys.exit("Kimai ist aus: KIMAI_URL und KIMAI_TOKEN fehlen.")
    try:
        with get_sessionmaker()() as session:
            lines = kimai.check(session, client, args.today or hints.today())
            session.rollback()
    except kimai.KimaiError as error:
        sys.exit(f"Kimai antwortet nicht wie erwartet: {error}")
    print("\n".join(lines))


def run_scheduler(args: argparse.Namespace) -> None:
    if not args.run:
        scheduler.serve()
        return
    job = next(job for job in scheduler.JOBS if job.name == args.run)
    if not scheduler.run_job(job, scheduler.utc_now()):
        sys.exit(f"Job {job.name} failed (details in the log above and in job_runs).")


def recompute_hints(args: argparse.Namespace) -> None:
    """Recompute every hint (as the nightly job does) and print the count per rule."""
    with get_sessionmaker()() as session, session.begin():
        found = hints.refresh_all(session, args.today)
    counts = Counter((f.rule, f.level) for f in found)
    print(f"{len(found)} hints on {len({f.appointment_id for f in found})} Termine.")
    for (rule_id, level), n in sorted(counts.items(), key=lambda x: (hints.LEVELS.index(x[0][1]), x[0][0])):
        print(f"  {level:<8} {rule_id:<22} {n}")


def demo_data(args: argparse.Namespace) -> None:
    """Fill an empty (throwaway) database with invented demo data and print the rows per table."""
    from sqlalchemy import make_url

    from metrics import demo
    from metrics.config import get_settings

    target = make_url(get_settings().database_url)
    print(f"Datenbank {target.database} auf {target.host}:{target.port}")
    day = args.today or hints.today()
    try:
        with get_sessionmaker()() as session, session.begin():
            if args.reset:
                demo.reset(session)
            result = demo.generate(session, day, args.seed, get_instance())
    except demo.NotEmpty as error:
        sys.exit(str(error))
    print(f"Demodaten angelegt (Startwert {args.seed}, Stichtag {day.isoformat()}):")
    for name, n in result.counts.items():
        print(f"  {name:<26} {n}")
    rules = ", ".join(f"{rule} {n}" for rule, n in sorted(result.hints.items()))
    print(f"{sum(result.hints.values())} Hinweise: {rules}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="metrics")
    commands = parser.add_subparsers(required=True)

    people = commands.add_parser("sync-instructors", help="Fetch instructor names and pictures from Slack")
    people.add_argument(
        "--pictures-only", action="store_true", help="only the profile pictures; keep the names as they are"
    )
    people.set_defaults(func=sync_instructor_profiles)

    password = commands.add_parser("hash-password", help="Print a TEAM_PASSWORD_HASH line for .env")
    password.set_defaults(func=print_password_hash)

    baseline = commands.add_parser("load-baseline", help="Load the baseline CSV once and freeze it")
    baseline.add_argument("csv", help="baseline CSV (columns as in tests/fixtures/baseline.csv)")
    baseline.add_argument("--version", required=True, help="name of this baseline, e.g. 2026-09-30")
    baseline.add_argument("--sha256", help="expected checksum; the load stops if the file differs")
    baseline.set_defaults(func=load_baseline_file)

    loop = commands.add_parser(
        "scheduler", help="Run the scheduler loop (stage moves, hints, calendar, Kimai, backup)"
    )
    loop.add_argument(
        "--run", choices=[job.name for job in scheduler.JOBS], help="run this one job now, then exit"
    )
    loop.set_defaults(func=run_scheduler)

    check = commands.add_parser("hints", help="Recompute every hint now and print the count per rule")
    check.add_argument("--today", type=date.fromisoformat, help="date the rules take as today")
    check.set_defaults(func=recompute_hints)

    fake = commands.add_parser(
        "fake-calendar", help="Serve a fake CalDAV calendar for local tries (outbox instead of e-mail)"
    )
    fake.add_argument("--host", default="127.0.0.1")
    fake.add_argument("--port", type=int, default=5232)
    fake.set_defaults(func=fake_calendar)

    fake_k = commands.add_parser(
        "fake-kimai", help="Serve a fake Kimai with invented users and absences for local tries"
    )
    fake_k.add_argument("--host", default="127.0.0.1")
    fake_k.add_argument("--port", type=int, default=8765)
    fake_k.add_argument("--today", type=date.fromisoformat, help="day the absences lie around")
    fake_k.add_argument(
        "--eingeschraenkt",
        action="store_true",
        help="play a token without the permissions for other users' contracts and absences",
    )
    fake_k.set_defaults(func=fake_kimai)

    check_k = commands.add_parser(
        "kimai-check",
        help="Show how Kimai's users match the people and what Kimai answers (read only, prints names)",
    )
    check_k.add_argument("--today", type=date.fromisoformat, help="day the absence window lies around")
    check_k.set_defaults(func=kimai_check)

    demo = commands.add_parser(
        "demo-data",
        help="Fill an empty database with invented demo data (screenshots, trials; never the real one)",
    )
    demo.add_argument("--seed", type=int, default=1, help="same seed and day, same data (default 1)")
    demo.add_argument(
        "--today", type=date.fromisoformat, help="day the data is built around (default: today)"
    )
    demo.add_argument(
        "--reset",
        action="store_true",
        help="first empty a database this command filled before (throwaway demo databases only)",
    )
    demo.set_defaults(func=demo_data)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
