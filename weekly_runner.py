"""Run the existing Phase 1 processor for a synchronized weekly OneDrive batch."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from openpyxl import load_workbook

from process_yardi import process_pdfs


PROJECT_DIR = Path(__file__).resolve().parent
STABILITY_SECONDS = 2.0
PDF_HEADER = b"%PDF-"


class BatchPending(Exception):
    """A batch is likely still being created or synchronized."""


class BatchInvalid(Exception):
    """The batch is complete enough to inspect but does not meet its contract."""


@dataclass(frozen=True)
class Settings:
    root: Path
    timezone: str
    expected_pdf_count: int
    retry_interval_seconds: int
    max_wait_minutes: int


def load_local_env(env_path: Path) -> None:
    """Load simple KEY=VALUE entries without adding a third-party dotenv dependency."""
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"'")
        if key:
            os.environ.setdefault(key, value)


def configure_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler()],
        force=True,
    )


def parse_settings(root: Path, environ: dict[str, str] | None = None) -> Settings:
    env = os.environ if environ is None else environ
    try:
        count = int(env.get("YARDI_EXPECTED_PDF_COUNT", "3"))
        retry = int(env.get("YARDI_RETRY_INTERVAL_SECONDS", "30"))
        wait = int(env.get("YARDI_MAX_WAIT_MINUTES", "30"))
    except ValueError as exc:
        raise ValueError("YARDI_EXPECTED_PDF_COUNT, YARDI_RETRY_INTERVAL_SECONDS, and YARDI_MAX_WAIT_MINUTES must be integers") from exc
    if count != 3:
        raise ValueError("Phase 1 requires YARDI_EXPECTED_PDF_COUNT=3")
    if retry < 1 or wait < 1:
        raise ValueError("Retry interval and maximum wait must be positive integers")
    timezone = env.get("YARDI_TIMEZONE", "America/Toronto")
    try:
        ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown YARDI_TIMEZONE: {timezone}") from exc
    return Settings(root=root, timezone=timezone, expected_pdf_count=count,
                    retry_interval_seconds=retry, max_wait_minutes=wait)


def _ready_metadata(ready_path: Path, run_date: date) -> dict:
    try:
        payload = json.loads(ready_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BatchPending(f"ready.json is not completely synchronized yet: {exc}") from exc
    if not isinstance(payload, dict):
        raise BatchInvalid("ready.json must contain a JSON object")
    status = payload.get("status")
    if status != "ready":
        raise BatchPending(f"ready.json status is {status!r}; waiting for 'ready'")
    if payload.get("run_date") != run_date.isoformat():
        raise BatchInvalid(f"ready.json run_date must be {run_date.isoformat()!r}")
    pdf_count = payload.get("pdf_count")
    if isinstance(pdf_count, bool) or not isinstance(pdf_count, int) or pdf_count != 3:
        raise BatchInvalid("ready.json pdf_count must be the integer 3")
    return payload


def _snapshot(files: list[Path]) -> tuple[tuple[str, int, int], ...]:
    try:
        return tuple((p.name, p.stat().st_size, p.stat().st_mtime_ns) for p in files)
    except OSError as exc:
        raise BatchPending(f"A PDF is not readable yet: {exc}") from exc


def _check_stable_pdf_files(files: list[Path], stability_seconds: float) -> None:
    if any(not p.is_file() for p in files):
        raise BatchPending("One or more PDFs are empty or still synchronizing")
    before = _snapshot(files)
    if any(size == 0 for _, size, _ in before):
        raise BatchPending("One or more PDFs are empty or still synchronizing")
    for path in files:
        try:
            with path.open("rb") as source:
                header = source.read(len(PDF_HEADER))
                if header != PDF_HEADER:
                    raise BatchPending(f"{path.name} does not yet have a complete PDF signature")
                source.seek(max(0, path.stat().st_size - 64))
                source.read(64)
        except OSError as exc:
            raise BatchPending(f"{path.name} is not readable yet: {exc}") from exc
    if stability_seconds:
        time.sleep(stability_seconds)
    after = _snapshot(files)
    if before != after:
        raise BatchPending("PDF size or modification time changed during the stability check")


def wait_for_ready_batch(
    dated_folder: Path,
    run_date: date,
    settings: Settings,
    logger: logging.Logger,
    *,
    sleep_fn: Callable[[float], None] = time.sleep,
    stability_seconds: float = STABILITY_SECONDS,
) -> list[Path]:
    deadline = time.monotonic() + settings.max_wait_minutes * 60
    input_dir = dated_folder / "input"
    while True:
        try:
            if not dated_folder.is_dir():
                raise BatchPending(f"Dated folder is not present yet: {dated_folder}")
            if not input_dir.is_dir():
                raise BatchPending(f"Input folder is not present yet: {input_dir}")
            ready_path = dated_folder / "ready.json"
            if not ready_path.is_file():
                raise BatchPending(f"ready.json is not present yet: {ready_path}")
            _ready_metadata(ready_path, run_date)
            pdfs = sorted((p for p in input_dir.iterdir() if p.is_file() and p.suffix.casefold() == ".pdf"), key=lambda p: p.name.casefold())
            if len(pdfs) < settings.expected_pdf_count:
                raise BatchPending(f"Found {len(pdfs)} of {settings.expected_pdf_count} required PDFs")
            if len(pdfs) > settings.expected_pdf_count:
                raise BatchInvalid(f"Found {len(pdfs)} PDFs; expected exactly {settings.expected_pdf_count}")
            _check_stable_pdf_files(pdfs, stability_seconds)
            # Re-list after the stability check so a newly synchronized file cannot be missed.
            final_pdfs = sorted((p for p in input_dir.iterdir() if p.is_file() and p.suffix.casefold() == ".pdf"), key=lambda p: p.name.casefold())
            if [p.name for p in final_pdfs] != [p.name for p in pdfs]:
                raise BatchPending("PDF list changed during the stability check")
            logger.info("PDF validation passed: %s", ", ".join(p.name for p in final_pdfs))
            for path in final_pdfs:
                logger.info("PDF readable and stable: %s (%d bytes)", path.name, path.stat().st_size)
            return final_pdfs
        except BatchInvalid:
            raise
        except BatchPending as exc:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Batch was not ready after {settings.max_wait_minutes} minutes: {exc}") from exc
            logger.warning("Waiting for OneDrive batch: %s; %.0f seconds remain", exc, remaining)
            sleep_fn(min(settings.retry_interval_seconds, remaining))


def fingerprint_files(files: list[Path]) -> list[dict[str, object]]:
    fingerprints: list[dict[str, object]] = []
    for path in files:
        before = path.stat()
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise BatchPending(f"{path.name} changed while calculating its source fingerprint")
        fingerprints.append({"name": path.name, "size_bytes": after.st_size, "sha256": digest.hexdigest()})
    return fingerprints


def write_json_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                         prefix=f".{path.name}.", suffix=".tmp", delete=False) as stream:
            tmp_path = Path(stream.name)
            json.dump(payload, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink()


def verify_workbook(path: Path, expected_rows_by_pdf: dict[str, int]) -> int:
    if not path.is_file() or path.stat().st_size == 0:
        raise RuntimeError("Phase 1 did not create a non-empty workbook")
    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        if len(workbook.sheetnames) != 4 or workbook.sheetnames[-1] != "Consolidated":
            raise RuntimeError(f"Unexpected workbook worksheets: {workbook.sheetnames}")
        property_sheets = workbook.worksheets[:-1]
        observed = [sheet.max_row - 1 for sheet in property_sheets]
        expected = list(expected_rows_by_pdf.values())
        if observed != expected:
            raise RuntimeError(f"Workbook row counts differ: {observed} vs {expected}")
        consolidated_rows = workbook["Consolidated"].max_row - 1
        if consolidated_rows != sum(expected):
            raise RuntimeError(f"Consolidated row count differs: {consolidated_rows} vs {sum(expected)}")
        return consolidated_rows
    finally:
        workbook.close()


def _status_payload(run_date: date, status: str, started_at: str, **fields: object) -> dict:
    return {"run_date": run_date.isoformat(), "status": status, "started_at": started_at, **fields}


def run_for_date(
    run_date: date,
    settings: Settings,
    logger: logging.Logger,
    *,
    force: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
    stability_seconds: float = STABILITY_SECONDS,
) -> int:
    started_clock = time.monotonic()
    started_at = datetime.now(ZoneInfo(settings.timezone)).isoformat(timespec="seconds")
    dated_folder = settings.root / run_date.isoformat()
    input_dir = dated_folder / "input"
    output_dir = dated_folder / "output"
    output_path = output_dir / f"Yardi_Consolidated_{run_date.isoformat()}.xlsx"
    status_path = output_dir / f"Yardi_Consolidated_{run_date.isoformat()}.status.json"
    temp_output: Path | None = None
    run_status_written = False
    row_counts: dict[str, int] = {}
    source_fingerprints: list[dict[str, object]] = []

    logger.info("Execution started at %s", started_at)
    logger.info("Processing date: %s", run_date.isoformat())
    logger.info("Input directory: %s", input_dir)
    logger.info("Output workbook path: %s", output_path)
    if run_date.weekday() != 0:
        logger.info("Execution status: skipped (processing date is not Monday)")
        logger.info("Execution duration: %.2f seconds", time.monotonic() - started_clock)
        return 0

    try:
        pdfs = wait_for_ready_batch(dated_folder, run_date, settings, logger,
                                    sleep_fn=sleep_fn, stability_seconds=stability_seconds)
        source_fingerprints = fingerprint_files(pdfs)
        if output_path.is_file() and status_path.is_file() and not force:
            try:
                existing = json.loads(status_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = {}
            if (existing.get("status") == "success"
                    and existing.get("run_date") == run_date.isoformat()
                    and existing.get("source_files") == source_fingerprints):
                logger.info("Idempotency check passed: unchanged source batch already has a successful report; skipping")
                logger.info("Output workbook path: %s", output_path)
                logger.info("Execution duration: %.2f seconds", time.monotonic() - started_clock)
                logger.info("Execution status: skipped (already completed)")
                return 0

        output_dir.mkdir(parents=True, exist_ok=True)
        write_json_atomic(status_path, _status_payload(
            run_date, "processing", started_at, input_directory=str(input_dir),
            source_files=source_fingerprints,
        ))
        run_status_written = True
        temp_output = output_dir / f".{output_path.stem}.{uuid.uuid4().hex}.staging.xlsx"

        def record_count(pdf_path: Path, count: int) -> None:
            row_counts[pdf_path.name] = count
            logger.info("Records extracted from %s: %d", pdf_path.name, count)

        phase_log = settings.root / "logs" / "weekly_automation.log"
        process_pdfs(pdfs, temp_output, phase_log, metrics_callback=record_count)
        consolidated_rows = verify_workbook(temp_output, row_counts)
        after_fingerprints = fingerprint_files(pdfs)
        if after_fingerprints != source_fingerprints:
            raise RuntimeError("One or more source PDFs changed while Phase 1 was processing")

        os.replace(temp_output, output_path)
        temp_output = None
        completed_at = datetime.now(ZoneInfo(settings.timezone)).isoformat(timespec="seconds")
        duration = round(time.monotonic() - started_clock, 2)
        success_payload = _status_payload(
            run_date, "success", started_at, completed_at=completed_at,
            input_directory=str(input_dir), pdf_files=[p.name for p in pdfs],
            source_files=source_fingerprints, records_by_pdf=row_counts,
            consolidated_rows=consolidated_rows, output_workbook=str(output_path),
            duration_seconds=duration,
        )
        write_json_atomic(status_path, success_payload)
        logger.info("Consolidated row count: %d", consolidated_rows)
        logger.info("Output workbook path: %s", output_path)
        logger.info("Execution duration: %.2f seconds", duration)
        logger.info("Execution status: success")
        return 0
    except Exception as exc:
        logger.exception("Execution status: failure (%s)", exc)
        if run_status_written:
            failed_at = datetime.now(ZoneInfo(settings.timezone)).isoformat(timespec="seconds")
            try:
                write_json_atomic(status_path, _status_payload(
                    run_date, "failed", started_at, failed_at=failed_at,
                    input_directory=str(input_dir), pdf_files=[p.name for p in sorted(input_dir.glob("*.pdf"))] if input_dir.is_dir() else [],
                    source_files=source_fingerprints, records_by_pdf=row_counts,
                    error=f"{type(exc).__name__}: {exc}",
                    duration_seconds=round(time.monotonic() - started_clock, 2),
                ))
            except Exception:
                logger.exception("Could not write failed run status sidecar")
        logger.info("Execution duration: %.2f seconds", time.monotonic() - started_clock)
        logger.info("Execution status: failure")
        return 1
    finally:
        if temp_output is not None and temp_output.exists():
            try:
                temp_output.unlink()
            except OSError:
                logger.warning("Could not remove incomplete staging workbook: %s", temp_output)


def _parse_date(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Date must use YYYY-MM-DD format") from exc


def latest_monday_on_or_before(day: date) -> date:
    return day - timedelta(days=day.weekday())


def select_due_mondays(root: Path, today: date) -> list[date]:
    """Select visible Monday batches through the latest due Monday.

    The latest due Monday is included even when OneDrive has not created its
    folder yet, allowing the normal synchronization retry window to apply.
    Older visible Monday folders are included for catch-up after missed runs.
    """
    latest_due = latest_monday_on_or_before(today)
    due_dates = {latest_due}
    if root.is_dir():
        for child in root.iterdir():
            if not child.is_dir():
                continue
            try:
                candidate = date.fromisoformat(child.name)
            except ValueError:
                continue
            if candidate.weekday() == 0 and candidate <= latest_due:
                due_dates.add(candidate)
    return sorted(due_dates)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=_parse_date, help="Manually select a processing Monday (YYYY-MM-DD)")
    parser.add_argument("--force", action="store_true", help="Reprocess even if an unchanged successful report exists")
    args = parser.parse_args(argv)

    load_local_env(PROJECT_DIR / ".env")
    root_value = os.environ.get("YARDI_AUTOMATION_ROOT", "").strip()
    if not root_value:
        logging.basicConfig(level=logging.ERROR, format="%(asctime)s %(levelname)s %(message)s")
        logging.error("YARDI_AUTOMATION_ROOT is not set; configure it in the environment or project .env file")
        return 2
    root = Path(root_value).expanduser()
    try:
        settings = parse_settings(root)
    except ValueError as exc:
        logging.basicConfig(level=logging.ERROR, format="%(asctime)s %(levelname)s %(message)s")
        logging.error("Invalid automation configuration: %s", exc)
        return 2

    log_path = settings.root / "logs" / "weekly_automation.log"
    configure_logging(log_path)
    logger = logging.getLogger("yardi.runner")
    try:
        zone = ZoneInfo(settings.timezone)
        today = datetime.now(zone).date()
    except ZoneInfoNotFoundError as exc:
        logger.error("Time zone data is unavailable for %s: %s", settings.timezone, exc)
        return 2
    if args.date is not None:
        run_dates = [args.date]
    else:
        run_dates = select_due_mondays(settings.root, today)
        logger.info("Local calendar date: %s", today.isoformat())
        logger.info("Monday batch dates selected for catch-up: %s", ", ".join(d.isoformat() for d in run_dates))

    final_code = 0
    for run_date in run_dates:
        if run_for_date(run_date, settings, logger, force=args.force) != 0:
            final_code = 1
    return final_code


if __name__ == "__main__":
    sys.exit(main())
