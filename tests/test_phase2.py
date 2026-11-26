from __future__ import annotations

import logging
import shutil
import unittest
import uuid
from pathlib import Path

import pandas as pd

from phase2_rdx import REQUIRED_COLUMNS, process_rdx_exports


def test_temp_root() -> Path:
    root = Path(__file__).resolve().parents[1] / ".tmp" / "phase2-tests" / uuid.uuid4().hex
    root.mkdir(parents=True)
    return root


class Phase2TransformTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = test_temp_root()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.logger = logging.getLogger(f"test.phase2.{uuid.uuid4().hex}")
        self.logger.addHandler(logging.NullHandler())
        self.logger.propagate = False

    def test_filters_and_combines_exports_with_required_columns(self) -> None:
        active = pd.DataFrame([
            ["A", "One", "Des Mille-Iles", "0101", "ignored"],
            ["B", "Two", "Grenadier", "B202", "ignored"],
            ["C", "Three", "Sumach", "0303", "ignored"],
            ["D", "Four", "Avondale", "0404", "ignored"],
            ["E", "Five", "Other residence", "0505", "ignored"],
        ], columns=["first_name", "last_name", "home_residence_name_en", "location_name_en", "extra"])
        non_active = pd.DataFrame([
            ["F", "Six", "Avondale", "0606"],
            ["G", "Seven", "Sumach", "0707"],
            ["H", "Eight", "Grenadier", "0808"],
        ], columns=REQUIRED_COLUMNS)
        active_path = self.root / "users_resident.csv"
        non_active_path = self.root / "users_non_active_resident.csv"
        output_path = self.root / "rdx" / "RDX_Residents_2026-11-02.csv"
        active.to_csv(active_path, index=False)
        non_active.to_csv(non_active_path, index=False)

        combined = process_rdx_exports(active_path, non_active_path, output_path, logger=self.logger)

        self.assertEqual(combined.columns.tolist(), REQUIRED_COLUMNS)
        self.assertEqual(len(combined), 5)
        self.assertEqual(combined["home_residence_name_en"].tolist(), [
            "Des Mille-Iles", "Grenadier", "Sumach", "Sumach", "Grenadier",
        ])
        self.assertEqual(combined["location_name"].tolist(), ["0101", "B202", "0303", "0707", "0808"])
        self.assertTrue(output_path.is_file())
        reloaded = pd.read_csv(output_path, dtype="string", keep_default_na=False, encoding="utf-8-sig")
        pd.testing.assert_frame_equal(reloaded, combined)

    def test_missing_required_columns_fail_without_output(self) -> None:
        active_path = self.root / "active.csv"
        non_active_path = self.root / "non_active.csv"
        active_path.write_text("first_name,last_name\nA,One\n", encoding="utf-8")
        non_active_path.write_text("first_name,last_name\nB,Two\n", encoding="utf-8")
        output_path = self.root / "combined.csv"

        with self.assertRaisesRegex(ValueError, "missing required columns"):
            process_rdx_exports(active_path, non_active_path, output_path, logger=self.logger)
        self.assertFalse(output_path.exists())


if __name__ == "__main__":
    unittest.main()
