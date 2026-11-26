from __future__ import annotations

import logging
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path

import pandas as pd

from phase3_reconcile import (
    DIAGNOSTIC_COLUMNS,
    OUTPUT_COLUMNS,
    REVIEW_COLUMNS,
    experimental_reconcile_dataframes,
    run_experimental_reconciliation,
    write_comparison_report,
)


MAPPING = {"sumach": "SUMACH", "grenadier": "GRENADIER"}


def yardi_frame(names: list[str], *, locations: list[str] | None = None,
                residences: list[str] | None = None) -> pd.DataFrame:
    size = len(names)
    return pd.DataFrame({
        "Resident Name": names,
        "location_name": locations or ["301"] * size,
        "home_residence_name_en": residences or ["Sumach"] * size,
        "Resident Care Level": ["L1"] * size,
        "Status": ["Current"] * size,
        "MoveIn Date": ["2026-01-01"] * size,
        "MoveOut Date": [""] * size,
        "Move Out Reason": [""] * size,
    })


def rdx_frame(names: list[str], *, locations: list[str] | None = None,
              residences: list[str] | None = None) -> pd.DataFrame:
    last_names: list[str] = []
    first_names: list[str] = []
    for name in names:
        if "," in name:
            last, first = name.split(",", 1)
            last_names.append(last.strip())
            first_names.append(first.strip())
        else:
            last_names.append(name)
            first_names.append("")
    size = len(names)
    return pd.DataFrame({
        "last_name": last_names,
        "first_name": first_names,
        "location_name": locations or ["301"] * size,
        "home_residence_name_en": residences or ["Sumach"] * size,
    })


class ExperimentalMatchingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.gettempdir()) / "yardi-phase3-experimental" / uuid.uuid4().hex
        self.root.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.logger = logging.getLogger(f"test.phase3.experimental.{uuid.uuid4().hex}")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False

    def match(self, yardi_names: list[str], rdx_names: list[str], **kwargs):
        return experimental_reconcile_dataframes(
            yardi_frame(yardi_names, **kwargs.pop("yardi_kwargs", {})),
            rdx_frame(rdx_names, **kwargs.pop("rdx_kwargs", {})),
            MAPPING,
            logger=self.logger,
            **kwargs,
        )

    def test_exact_matches_remain_present_and_original_schema_is_unchanged(self) -> None:
        original, enhanced, review, summary = self.match(["Doe, Jane"], ["Doe, Jane"])
        self.assertEqual(original.columns.tolist(), OUTPUT_COLUMNS)
        self.assertEqual(enhanced.columns.tolist(), OUTPUT_COLUMNS + DIAGNOSTIC_COLUMNS)
        self.assertEqual(original.loc[0, "Filtered_Status"], "Present")
        self.assertEqual(enhanced.loc[0, "Filtered_Status"], "Present")
        self.assertEqual(enhanced.loc[0, "Match_Method"], "Exact")
        self.assertTrue(review.empty)
        self.assertEqual(summary.loc[summary["Metric"].eq("Exact matches preserved"), "Value"].iloc[0], 1)

    def test_summary_counts_unique_yardi_rows_despite_exact_duplicate_matches(self) -> None:
        original, enhanced, _, summary = experimental_reconcile_dataframes(
            yardi_frame(["Doe, Jane"]),
            rdx_frame(["Doe, Jane", "Doe, Jane"]),
            MAPPING,
            logger=self.logger,
        )
        self.assertEqual(len(original), 2)  # preserve the exact join's duplicate output rows
        self.assertEqual(len(enhanced), len(original))
        metrics = dict(zip(summary["Metric"], summary["Value"]))
        self.assertEqual(metrics["Total Phase 1 residents"], 1)
        self.assertEqual(metrics["Original Present count"], 1)
        self.assertEqual(metrics["Exact matches preserved"], 1)

    def test_truncated_prefix_single_candidate_needs_review(self) -> None:
        original, enhanced, review, _ = self.match(
            ["Bianco, Monsignor…"], ["Bianco, Monsignor Samuel"]
        )
        self.assertEqual(original.loc[0, "Filtered_Status"], "Missing")
        self.assertEqual(enhanced.loc[0, "Filtered_Status"], "Needs Review")
        self.assertEqual(enhanced.loc[0, "Match_Method"], "Truncated Prefix")
        self.assertEqual(review.loc[0, "RDX Candidate Name"], "Bianco, Monsignor Samuel")
        self.assertEqual(review.loc[0, "Match Confidence"], "Strong")

    def test_three_period_truncation_marker_is_detected(self) -> None:
        _, enhanced, review, _ = self.match(
            ["Bianco, Monsignor..."], ["Bianco, Monsignor Samuel"]
        )
        self.assertEqual(enhanced.loc[0, "Match_Method"], "Truncated Prefix")
        self.assertEqual(review.loc[0, "Match Method"], "Truncated Prefix")

    def test_truncated_prefix_keeps_every_candidate(self) -> None:
        _, enhanced, review, summary = self.match(
            ["Bianco, Monsignor…"],
            ["Bianco, Monsignor Samuel", "Bianco, Monsignor Sara"],
        )
        self.assertEqual(len(enhanced), 1)
        self.assertEqual(enhanced.loc[0, "Match_Method"], "Ambiguous Prefix")
        self.assertEqual(len(review), 2)
        self.assertEqual(review["Candidate Count"].tolist(), [2, 2])
        self.assertEqual(set(review["Match Confidence"]), {"Ambiguous"})
        value = summary.loc[summary["Metric"].eq("Ambiguous matches"), "Value"].iloc[0]
        self.assertEqual(value, 1)

    def test_short_prefix_is_not_accepted_and_missing_names_do_not_fuzzy_match(self) -> None:
        _, enhanced, review, _ = self.match(
            ["Lee, Ann…", ""], ["Lee, Annabelle", ""]
        )
        self.assertEqual(enhanced["Filtered_Status"].tolist(), ["Missing", "Missing"])
        self.assertEqual(review["Match Method"].tolist(), ["No Candidate Found", "No Candidate Found"])
        self.assertEqual(review["Candidate Count"].tolist(), [0, 0])

    def test_fuzzy_typo_and_accent_punctuation_differences_are_review_only(self) -> None:
        _, enhanced, review, _ = self.match(
            ["Doe, Jnae", "Garcia, Jose", "Oneil, Anne"],
            ["Doe, Jane", "García, José", "O'Neil, Anne"],
        )
        self.assertEqual(enhanced["Filtered_Status"].tolist(), ["Needs Review"] * 3)
        self.assertEqual(enhanced["Match_Method"].tolist(), ["Fuzzy"] * 3)
        self.assertEqual(len(review), 3)
        self.assertTrue(review["Match Score"].ge(80).all())
        self.assertFalse(enhanced["Filtered_Status"].eq("Present").any())

    def test_location_and_residence_mismatches_never_become_candidates(self) -> None:
        _, enhanced_by_location, review_by_location, _ = self.match(
            ["Doe, Jane…"], ["Doe, Jane Smith"],
            yardi_kwargs={"locations": ["301"], "residences": ["Sumach"]},
            rdx_kwargs={"locations": ["302"], "residences": ["Sumach"]},
        )
        _, enhanced_by_residence, review_by_residence, _ = self.match(
            ["Doe, Jane…"], ["Doe, Jane Smith"],
            yardi_kwargs={"locations": ["301"], "residences": ["Sumach"]},
            rdx_kwargs={"locations": ["301"], "residences": ["Grenadier"]},
        )
        for enhanced, review in ((enhanced_by_location, review_by_location),
                                 (enhanced_by_residence, review_by_residence)):
            self.assertEqual(enhanced.loc[0, "Filtered_Status"], "Missing")
            self.assertEqual(review.loc[0, "Match Method"], "No Candidate Found")

    def test_similar_candidates_within_ambiguity_gap_are_flagged(self) -> None:
        _, enhanced, review, _ = self.match(
            ["Miller, Jonathen"], ["Miller, Jonathan", "Miller, Jonathin"],
            apply_high_confidence=True,
        )
        self.assertEqual(enhanced.loc[0, "Filtered_Status"], "Needs Review")
        self.assertEqual(len(review), 2)
        self.assertEqual(set(review["Match Confidence"]), {"Ambiguous"})

    def test_one_rdx_candidate_competing_for_two_yardi_rows_is_conflict(self) -> None:
        _, enhanced, review, summary = self.match(
            ["Bianco, Monsignor Samuel…", "Bianco, Monsignor Samuel J…"],
            ["Bianco, Monsignor Samuel James"],
            apply_high_confidence=True,
        )
        self.assertEqual(len(enhanced), 2)
        self.assertEqual(set(enhanced["Filtered_Status"]), {"Needs Review"})
        self.assertEqual(set(review["Match Confidence"]), {"Conflict"})
        self.assertEqual(summary.loc[summary["Metric"].eq("Ambiguous matches"), "Value"].iloc[0], 2)

    def test_apply_high_confidence_promotes_only_score_strictly_above_90(self) -> None:
        high = experimental_reconcile_dataframes(
            yardi_frame(["Smith, Jonathon"]),
            rdx_frame(["Smith, Jonathan"]),
            MAPPING,
            apply_high_confidence=True,
            logger=self.logger,
        )
        _, enhanced_high, review_high, summary_high = high
        self.assertEqual(enhanced_high.loc[0, "Original_Filtered_Status"], "Missing")
        self.assertEqual(enhanced_high.loc[0, "Match_Score"], 93.33333333333333)
        self.assertEqual(enhanced_high.loc[0, "Filtered_Status"], "Present")
        self.assertFalse(enhanced_high.loc[0, "Review_Required"])
        self.assertTrue(review_high.empty)
        self.assertEqual(
            summary_high.loc[summary_high["Metric"].eq("High-confidence matches promoted"), "Value"].iloc[0],
            1,
        )

        exact_threshold = experimental_reconcile_dataframes(
            yardi_frame(["Doe, Janes"]),
            rdx_frame(["Doe, James"]),
            MAPPING,
            apply_high_confidence=True,
            logger=self.logger,
        )
        _, enhanced_90, review_90, _ = exact_threshold
        self.assertEqual(enhanced_90.loc[0, "Match_Score"], 90)
        self.assertEqual(enhanced_90.loc[0, "Filtered_Status"], "Needs Review")
        self.assertEqual(review_90.loc[0, "Suggested Status"], "Needs Review")

    def test_run_with_apply_writes_promoted_production_report(self) -> None:
        phase1_path = self.root / "phase1.xlsx"
        phase2_path = self.root / "phase2.csv"
        mapping_path = self.root / "location_mapping.csv"
        production_path = self.root / "Yardi_Final_Reconciliation_2026-11-02.xlsx"
        comparison_path = self.root / "Phase3_Matching_Comparison_2026-11-02.xlsx"
        yardi_frame(["Smith, Jonathon", "Doe, Janes", "Miller, Jonathen"]).to_excel(
            phase1_path, sheet_name="Consolidated", index=False
        )
        rdx_frame([
            "Smith, Jonathan", "Doe, James", "Miller, Jonathan", "Miller, Jonathin",
        ]).to_csv(phase2_path, index=False)
        pd.DataFrame([
            ["Sumach", "SUMACH"], ["Grenadier", "GRENADIER"],
        ], columns=["Original Location", "Standardized Location"]).to_csv(mapping_path, index=False)

        run_experimental_reconciliation(
            phase1_path,
            phase2_path,
            mapping_path,
            comparison_path,
            apply_high_confidence=True,
            production_output_path=production_path,
            logger=self.logger,
        )

        production = pd.read_excel(production_path, sheet_name="Reconciliation", dtype="string")
        comparison = pd.read_excel(comparison_path, sheet_name="Enhanced Results", dtype="string")
        review = pd.read_excel(comparison_path, sheet_name="Match Review", dtype="string")
        self.assertEqual(production.columns.tolist(), OUTPUT_COLUMNS)
        self.assertEqual(production["Filtered_Status"].tolist(), ["Present", "Missing", "Missing"])
        self.assertEqual(comparison["Filtered_Status"].tolist(), ["Present", "Needs Review", "Needs Review"])
        self.assertEqual(comparison["Suggested_Filtered_Status"].tolist(), ["Present", "Needs Review", "Needs Review"])
        self.assertEqual(len(review), 3)  # exact 90 and ambiguous candidates remain for review

    def test_case_spacing_and_unicode_normalization_do_not_change_exact_rules(self) -> None:
        # The existing exact pass already handles case and repeated whitespace.
        original, enhanced, _, _ = self.match(
            ["  DOE,   Jane  "], ["doe, jane"]
        )
        self.assertEqual(original.loc[0, "Filtered_Status"], "Present")
        self.assertEqual(enhanced.loc[0, "Match_Method"], "Exact")

    def test_experimental_logs_omit_resident_names(self) -> None:
        messages: list[str] = []

        class Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                messages.append(record.getMessage())

        handler = Capture()
        self.logger.addHandler(handler)
        self.addCleanup(self.logger.removeHandler, handler)
        self.match(["Private Resident, Example…"], ["Private Resident, Example Person"])
        self.assertFalse(any("Private Resident" in message for message in messages))

    def test_comparison_workbook_has_four_sheets_and_preserves_existing_file(self) -> None:
        original, enhanced, review, summary = self.match(
            ["Bianco, Monsignor…"], ["Bianco, Monsignor Samuel"]
        )
        target = self.root / "Phase3_Matching_Comparison_2026-11-02.xlsx"
        first = write_comparison_report(original, enhanced, review, summary, target)
        original_bytes = first.read_bytes()
        second = write_comparison_report(original, enhanced, review, summary, target)
        self.assertEqual(first, target)
        self.assertNotEqual(second, first)
        self.assertEqual(first.read_bytes(), original_bytes)
        with pd.ExcelFile(second, engine="openpyxl") as book:
            self.assertEqual(book.sheet_names, ["Original Results", "Enhanced Results", "Match Review", "Summary"])
        review_check = pd.read_excel(second, sheet_name="Match Review", dtype="string")
        self.assertEqual(review_check.columns.tolist(), REVIEW_COLUMNS)


if __name__ == "__main__":
    unittest.main()
