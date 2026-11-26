from __future__ import annotations

import json
import contextlib
import io
import logging
import os
import shutil
import unittest
import uuid
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from openpyxl import Workbook

import weekly_runner
from weekly_runner import Settings, run_for_date, select_due_mondays


MONDAY = date(2026, 11, 2)


def quiet_logger() -> logging.Logger:
    logger = logging.getLogger(f"test.weekly_runner.{id(object())}")
    logger.handlers = [logging.NullHandler()]
    logger.propagate = False
    logger.setLevel(logging.INFO)
    return logger


def settings(root: Path, *, max_wait: int = 1) -> Settings:
    return Settings(root, "America/Toronto", 3, 30, max_wait)


def create_batch(root: Path, *, pdf_count: int = 3, ready_payload: object | None = None) -> Path:
    folder = root / MONDAY.isoformat()
    input_dir = folder / "input"
    input_dir.mkdir(parents=True)
    for index in range(pdf_count):
        (input_dir / f"Report{index + 1}.pdf").write_bytes(b"%PDF-1.7\nlocal test payload\n%%EOF")
    (input_dir / ".keep").write_text("", encoding="utf-8")
    if ready_payload is not None:
        (folder / "ready.json").write_text(json.dumps(ready_payload), encoding="utf-8")
    return folder


def write_test_workbook(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    workbook = Workbook()
    first = workbook.active
    first.title = "Property 1"
    first.append(["Resident Code"])
    first.append(["a"])
    for name in ("Property 2", "Property 3"):
        sheet = workbook.create_sheet(name)
        sheet.append(["Resident Code"])
        sheet.append([name])
    consolidated = workbook.create_sheet("Consolidated")
    consolidated.append(["Resident Code"])
    for value in ("a", "Property 2", "Property 3"):
        consolidated.append([value])
    workbook.save(path)
    workbook.close()
    return path


def mock_phase1_processor(pdf_paths, output_path, log_path, metrics_callback=None):
    if metrics_callback is not None:
        for pdf_path in pdf_paths:
            metrics_callback(pdf_path, 1)
    return write_test_workbook(output_path)


def test_temp_root() -> Path:
    root = Path(__file__).resolve().parents[1] / ".tmp" / "runner-tests" / uuid.uuid4().hex
    root.mkdir(parents=True)
    return root


class WeeklyRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = test_temp_root()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.logger = quiet_logger()

    def _fast_virtual_clock(self):
        clock = [0.0]

        def sleep(seconds: float) -> None:
            clock[0] += seconds

        return clock, sleep

    def test_missing_dated_folder_times_out_without_processing(self) -> None:
        clock, sleep = self._fast_virtual_clock()
        with patch.object(weekly_runner.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(weekly_runner, "process_pdfs") as process:
            result = run_for_date(MONDAY, settings(self.root), self.logger, sleep_fn=sleep, stability_seconds=0)
        self.assertEqual(result, 1)
        process.assert_not_called()

    def test_incomplete_pdf_batch_is_not_processed(self) -> None:
        create_batch(self.root, pdf_count=2, ready_payload={"status": "ready", "run_date": MONDAY.isoformat(), "pdf_count": 3})
        clock, sleep = self._fast_virtual_clock()
        with patch.object(weekly_runner.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(weekly_runner, "process_pdfs") as process:
            result = run_for_date(MONDAY, settings(self.root), self.logger, sleep_fn=sleep, stability_seconds=0)
        self.assertEqual(result, 1)
        process.assert_not_called()

    def test_invalid_ready_json_is_not_processed(self) -> None:
        folder = create_batch(self.root, ready_payload={"status": "ready", "run_date": "2026-11-09", "pdf_count": 3})
        with patch.object(weekly_runner, "process_pdfs") as process:
            result = run_for_date(MONDAY, settings(self.root), self.logger, stability_seconds=0)
        self.assertEqual(result, 1)
        process.assert_not_called()
        self.assertFalse((folder / "output").exists())

    def test_missing_ready_json_retries_then_fails(self) -> None:
        create_batch(self.root)
        clock, sleep = self._fast_virtual_clock()
        with patch.object(weekly_runner.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(weekly_runner, "process_pdfs") as process:
            result = run_for_date(MONDAY, settings(self.root), self.logger, sleep_fn=sleep, stability_seconds=0)
        self.assertEqual(result, 1)
        process.assert_not_called()

    def test_duplicate_execution_skips_unchanged_successful_batch(self) -> None:
        create_batch(self.root, ready_payload={"status": "ready", "run_date": MONDAY.isoformat(), "pdf_count": 3})
        with patch.object(weekly_runner, "process_pdfs", side_effect=mock_phase1_processor) as process:
            first = run_for_date(MONDAY, settings(self.root), self.logger, stability_seconds=0)
            second = run_for_date(MONDAY, settings(self.root), self.logger, stability_seconds=0)
        self.assertEqual((first, second), (0, 0))
        process.assert_called_once()

    def test_force_reprocesses_an_existing_success(self) -> None:
        create_batch(self.root, ready_payload={"status": "ready", "run_date": MONDAY.isoformat(), "pdf_count": 3})
        with patch.object(weekly_runner, "process_pdfs", side_effect=mock_phase1_processor) as process:
            first = run_for_date(MONDAY, settings(self.root), self.logger, stability_seconds=0)
            forced = run_for_date(MONDAY, settings(self.root), self.logger, force=True, stability_seconds=0)
        self.assertEqual((first, forced), (0, 0))
        self.assertEqual(process.call_count, 2)

    def test_failed_execution_can_be_retried(self) -> None:
        folder = create_batch(self.root, ready_payload={"status": "ready", "run_date": MONDAY.isoformat(), "pdf_count": 3})
        with patch.object(weekly_runner, "process_pdfs", side_effect=RuntimeError("simulated processing error")):
            failed = run_for_date(MONDAY, settings(self.root), self.logger, stability_seconds=0)
        report = folder / "output" / f"Yardi_Consolidated_{MONDAY.isoformat()}.xlsx"
        self.assertEqual(failed, 1)
        self.assertFalse(report.exists())
        self.assertEqual(json.loads((folder / "output" / f"Yardi_Consolidated_{MONDAY.isoformat()}.status.json").read_text())['status'], 'failed')
        with patch.object(weekly_runner, "process_pdfs", side_effect=mock_phase1_processor) as process:
            retried = run_for_date(MONDAY, settings(self.root), self.logger, stability_seconds=0)
        self.assertEqual(retried, 0)
        process.assert_called_once()
        self.assertTrue(report.is_file())

    def test_non_monday_date_exits_without_touching_batch(self) -> None:
        with patch.object(weekly_runner, "process_pdfs") as process:
            result = run_for_date(date(2026, 11, 3), settings(self.root), self.logger)
        self.assertEqual(result, 0)
        process.assert_not_called()

    def test_tuesday_default_selection_uses_previous_monday(self) -> None:
        (self.root / "2026-11-02").mkdir()
        self.assertEqual(select_due_mondays(self.root, date(2026, 11, 3)), [date(2026, 11, 2)])

    def test_selection_catches_up_all_visible_monday_folders(self) -> None:
        for folder_name in ("2026-11-02", "2026-11-09", "2026-11-10", "notes"):
            (self.root / folder_name).mkdir()
        self.assertEqual(
            select_due_mondays(self.root, date(2026, 11, 10)),
            [date(2026, 11, 2), date(2026, 11, 9)],
        )

    def test_latest_due_monday_is_selected_while_folder_syncs(self) -> None:
        self.assertEqual(select_due_mondays(self.root, date(2026, 11, 3)), [date(2026, 11, 2)])

    @unittest.skipUnless(os.environ.get("YARDI_SAMPLE_PDF_DIR"), "Set YARDI_SAMPLE_PDF_DIR to run the real-PDF integration check")
    def test_real_pdfs_generate_workbook_matching_phase1(self) -> None:
        sample_dir = Path(os.environ["YARDI_SAMPLE_PDF_DIR"])
        sample_pdfs = [sample_dir / f"Chartwell_Resident_Status_with_dates_{code}.pdf" for code in ("11271", "11202", "11199")]
        self.assertTrue(all(path.is_file() for path in sample_pdfs), f"Missing sample PDF(s) in {sample_dir}")
        folder = self.root / MONDAY.isoformat()
        input_dir = folder / "input"
        input_dir.mkdir(parents=True)
        for source in sample_pdfs:
            shutil.copy2(source, input_dir / source.name)
        (folder / "ready.json").write_text(
            json.dumps({"status": "ready", "run_date": MONDAY.isoformat(), "pdf_count": 3}), encoding="utf-8"
        )

        with contextlib.redirect_stderr(io.StringIO()):
            result = run_for_date(MONDAY, settings(self.root), self.logger, stability_seconds=0)
        self.assertEqual(result, 0)
        generated = folder / "output" / f"Yardi_Consolidated_{MONDAY.isoformat()}.xlsx"
        reference = Path(__file__).resolve().parents[1] / "output" / "Yardi_Resident_Reconciliation_Phase1.xlsx"
        self.assertTrue(generated.is_file())
        reference_book = pd.ExcelFile(reference)
        generated_book = pd.ExcelFile(generated)
        self.assertEqual(set(generated_book.sheet_names), set(reference_book.sheet_names))
        for sheet in reference_book.sheet_names[:-1]:
            pd.testing.assert_frame_equal(
                pd.read_excel(generated, sheet_name=sheet, dtype="string"),
                pd.read_excel(reference, sheet_name=sheet, dtype="string"),
            )
        reference_rows = pd.read_excel(reference, sheet_name="Consolidated", dtype="string")
        generated_rows = pd.read_excel(generated, sheet_name="Consolidated", dtype="string")
        columns = reference_rows.columns.tolist()
        pd.testing.assert_frame_equal(
            generated_rows.sort_values(columns, na_position="last").reset_index(drop=True),
            reference_rows.sort_values(columns, na_position="last").reset_index(drop=True),
        )


if __name__ == "__main__":
    unittest.main()
