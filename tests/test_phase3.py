from __future__ import annotations

import logging
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path

import pandas as pd

from phase3_reconcile import (
    OUTPUT_COLUMNS,
    read_mapping,
    reconcile_dataframes,
    write_report,
)


MAPPING_ROWS = [
    ("Sumach", "SUMACH"),
    ("The Sumach by Chartwell", "SUMACH"),
    ("Grenadier", "GRENADIER"),
    ("Grenadier Retirement Residence", "GRENADIER"),
    ("Des Mille-Iles", "DES MILLE-ILES"),
    ("Des Mille-Iles résidence pour retraités", "DES MILLE-ILES"),
    ("Des Mil...", "DES MILLE-ILES"),
    ("Grenad...", "GRENADIER"),
    ("The ...", "SUMACH"),
]


def phase1_frame(residences: list[str], names: list[str] | None = None) -> pd.DataFrame:
    names = names or ["Doe, Jane"] * len(residences)
    return pd.DataFrame({
        "Resident Name": names,
        "location_name": ["A101"] * len(residences),
        "home_residence_name_en": residences,
        "Resident Care Level": ["L1"] * len(residences),
        "Status": ["Current"] * len(residences),
        "MoveIn Date": ["2026-01-01"] * len(residences),
        "MoveOut Date": [""] * len(residences),
        "Move Out Reason": [""] * len(residences),
    })


def phase2_frame(residences: list[str], *, first: str = "Jane", last: str = "Doe") -> pd.DataFrame:
    return pd.DataFrame({
        "first_name": [first] * len(residences),
        "last_name": [last] * len(residences),
        "location_name": ["A101"] * len(residences),
        "home_residence_name_en": residences,
    })


class Phase3ReconciliationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.gettempdir()) / "yardi-phase3-tests" / uuid.uuid4().hex
        self.root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.logger = logging.getLogger(f"test.phase3.{uuid.uuid4().hex}")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False

    def make_mapping(self) -> dict[str, str]:
        path = self.root / "location_mapping.csv"
        pd.DataFrame(MAPPING_ROWS, columns=["Original Location", "Standardized Location"]).to_csv(path, index=False)
        return read_mapping(path)

    def test_screenshot_mappings_and_clipped_aliases(self) -> None:
        mapping = self.make_mapping()
        expected = {
            "sumach": "SUMACH",
            "the sumach by chartwell": "SUMACH",
            "grenadier": "GRENADIER",
            "grenadier retirement residence": "GRENADIER",
            "des mille-iles": "DES MILLE-ILES",
            "des mille-iles résidence pour retraités": "DES MILLE-ILES",
            "des mil...": "DES MILLE-ILES",
            "grenad...": "GRENADIER",
            "the ...": "SUMACH",
        }
        self.assertEqual(mapping, expected)

    def test_three_key_match_normalizes_name_and_keeps_display_name(self) -> None:
        report = reconcile_dataframes(
            phase1_frame(["Sumach"], ["  DOE,   Jane "]),
            phase2_frame(["The Sumach by Chartwell"], first=" jane ", last=" doe "),
            self.make_mapping(),
            logger=self.logger,
        )
        self.assertEqual(report.loc[0, "Filtered_Status"], "Present")
        self.assertEqual(report.loc[0, "Name"], "DOE, Jane")
        self.assertEqual(report.loc[0, "LocationMapping.Standardized Location"], "SUMACH")

    def test_location_and_standardized_residence_are_independent_join_keys(self) -> None:
        yardi = phase1_frame(["Sumach", "Grenadier"], ["Doe, Jane", "Roe, Joe"])
        yardi.loc[0, "location_name"] = "B202"  # same resident and residence, different unit
        rdx = pd.concat([
            phase2_frame(["Sumach"], first="Jane", last="Doe"),
            phase2_frame(["Sumach"], first="Joe", last="Roe"),  # same name and unit, different residence
        ], ignore_index=True)
        report = reconcile_dataframes(yardi, rdx, self.make_mapping(), logger=self.logger)
        self.assertEqual(report["Filtered_Status"].tolist(), ["Missing", "Missing"])

    def test_misses_and_duplicate_rdx_matches_are_visible(self) -> None:
        yardi = phase1_frame(["Sumach", "Grenadier"], ["Doe, Jane", "Roe, Joe"])
        rdx = pd.concat([
            phase2_frame(["Sumach"]),
            phase2_frame(["Sumach"]),
        ], ignore_index=True)
        report = reconcile_dataframes(yardi, rdx, self.make_mapping(), logger=self.logger)
        jane = report.loc[report["Name"].eq("Doe, Jane")]
        joe = report.loc[report["Name"].eq("Roe, Joe")]
        self.assertEqual(len(jane), 2)
        self.assertEqual(jane["Filtered_Status"].tolist(), ["Present", "Present"])
        self.assertEqual(len(joe), 1)
        self.assertEqual(joe.iloc[0]["Filtered_Status"], "Missing")

    def test_unmapped_residences_are_reported_and_never_match(self) -> None:
        records: list[str] = []
        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record.getMessage())
        self.logger.addHandler(Capture())
        self.addCleanup(self.logger.handlers.clear)
        report = reconcile_dataframes(
            phase1_frame(["Unknown Residence"]),
            phase2_frame(["Unknown Residence"]),
            self.make_mapping(),
            logger=self.logger,
        )
        self.assertEqual(report.loc[0, "Filtered_Status"], "Missing")
        self.assertTrue(pd.isna(report.loc[0, "LocationMapping.Standardized Location"]))
        self.assertTrue(any("Unknown Residence" in message for message in records))

    def test_writes_and_reloads_workbook_with_required_columns(self) -> None:
        report = reconcile_dataframes(
            phase1_frame(["Des Mil..."]),
            phase2_frame(["Des Mille-Iles"]),
            self.make_mapping(),
            logger=self.logger,
        )
        path = write_report(report, self.root / "output" / "report.xlsx")
        reloaded = pd.read_excel(path, sheet_name="Reconciliation", dtype="string", engine="openpyxl")
        self.assertEqual(reloaded.columns.tolist(), OUTPUT_COLUMNS)
        self.assertEqual(len(reloaded), 1)
        self.assertEqual(reloaded.loc[0, "Filtered_Status"], "Present")


if __name__ == "__main__":
    unittest.main()
