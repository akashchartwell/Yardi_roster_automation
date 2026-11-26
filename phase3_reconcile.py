"""Join the Phase 1 Yardi workbook with the Phase 2 RDX CSV."""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
import tempfile
import unicodedata
import uuid
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from weekly_runner import PROJECT_DIR, configure_logging, latest_monday_on_or_before, load_local_env


PHASE1_REQUIRED = [
    "Resident Name", "location_name", "home_residence_name_en", "Resident Care Level",
    "Status", "MoveIn Date", "MoveOut Date", "Move Out Reason",
]
PHASE2_REQUIRED = ["first_name", "last_name", "location_name", "home_residence_name_en"]
MAPPING_COLUMNS = ["Original Location", "Standardized Location"]
OUTPUT_COLUMNS = [
    "Name", "location_name", "Resident Care Level", "Status", "MoveIn Date", "MoveOut Date",
    "Move Out Reason", "LocationMapping.Standardized Location", "Filtered_Status",
]
COMPARISON_SHEETS = ["Original Results", "Enhanced Results", "Match Review", "Summary"]
DIAGNOSTIC_COLUMNS = [
    "Match_Method", "Match_Score", "Matched_RDX_Name", "Review_Required",
    "Original_Filtered_Status", "Suggested_Filtered_Status",
]
REVIEW_COLUMNS = [
    "Yardi Name", "RDX Candidate Name", "Yardi Location", "RDX Location",
    "Standardized Residence", "Match Method", "Match Score", "Candidate Rank",
    "Candidate Count", "Match Confidence", "Review Required", "Suggested Status",
    "Original Filtered_Status",
]
SUMMARY_METRICS = [
    "Total Phase 1 residents", "Original Present count", "Original Missing count",
    "Exact matches preserved", "High-confidence matches promoted", "Truncated-prefix candidates",
    "Fuzzy-match candidates", "Ambiguous matches", "Needs Review count", "Remaining Missing count",
    "Percentage of original Missing identified as possible matches",
]


def _clean_text(series: pd.Series) -> pd.Series:
    return series.astype("string").fillna("").str.replace(r"\s+", " ", regex=True).str.strip()


def _match_text(series: pd.Series) -> pd.Series:
    return _clean_text(series).str.casefold()


def read_mapping(mapping_path: Path) -> dict[str, str]:
    if not mapping_path.is_file():
        raise FileNotFoundError(f"Residence mapping file not found: {mapping_path}")
    mapping = pd.read_csv(mapping_path, dtype="string", keep_default_na=False, encoding="utf-8-sig")
    mapping.columns = [str(column).strip() for column in mapping.columns]
    missing = sorted(set(MAPPING_COLUMNS) - set(mapping.columns))
    if missing:
        raise ValueError(f"Residence mapping file is missing columns: {missing}")
    mapping = mapping[MAPPING_COLUMNS].copy()
    mapping["Original Location"] = _clean_text(mapping["Original Location"])
    mapping["Standardized Location"] = _clean_text(mapping["Standardized Location"])
    if (mapping["Original Location"].eq("") | mapping["Standardized Location"].eq("")).any():
        raise ValueError("Residence mapping has a blank original or standardized location")
    mapping["__mapping_key"] = _match_text(mapping["Original Location"])
    duplicate_keys = mapping.loc[mapping["__mapping_key"].duplicated(keep=False), "Original Location"].tolist()
    if duplicate_keys:
        raise ValueError(f"Residence mapping has duplicate original locations: {sorted(set(duplicate_keys))}")
    return dict(zip(mapping["__mapping_key"], mapping["Standardized Location"]))


def _standardize_residences(
    frame: pd.DataFrame, source_name: str, mapping: dict[str, str], log: logging.Logger
) -> pd.Series:
    if "home_residence_name_en" not in frame.columns:
        raise ValueError(f"{source_name} is missing required column: home_residence_name_en")
    source_values = _clean_text(frame["home_residence_name_en"])
    standardized = _match_text(source_values).map(mapping)
    unmapped = sorted(source_values[standardized.isna()].drop_duplicates().tolist())
    if unmapped:
        log.warning("Unmapped home_residence_name_en values in %s (not eligible to match): %s", source_name, unmapped)
    return standardized.astype("string")


def _require_columns(frame: pd.DataFrame, columns: list[str], source_name: str) -> None:
    missing = sorted(set(columns) - set(frame.columns))
    if missing:
        raise ValueError(f"{source_name} is missing required columns: {missing}")


def _prepare_reconciliation_sources(
    phase1: pd.DataFrame,
    phase2: pd.DataFrame,
    mapping: dict[str, str],
    log: logging.Logger,
) -> tuple[pd.DataFrame, pd.DataFrame, list[str]]:
    _require_columns(phase1, PHASE1_REQUIRED, "Phase 1 Consolidated sheet")
    _require_columns(phase2, PHASE2_REQUIRED, "Phase 2 RDX CSV")

    yardi = phase1.copy().reset_index(drop=True)
    rdx = phase2.copy().reset_index(drop=True)
    yardi["__phase1_row_id"] = range(len(yardi))
    rdx["__rdx_row_id"] = range(len(rdx))
    yardi["Name"] = _clean_text(yardi["Resident Name"])
    rdx["Name"] = _clean_text(rdx["last_name"]) + ", " + _clean_text(rdx["first_name"])
    yardi["LocationMapping.Standardized Location"] = _standardize_residences(
        yardi, "Phase 1 Consolidated sheet", mapping, log
    )
    rdx["LocationMapping.Standardized Location"] = _standardize_residences(
        rdx, "Phase 2 RDX CSV", mapping, log
    )

    join_columns = ["__join_name", "__join_location", "__join_residence"]
    yardi["__join_name"] = _match_text(yardi["Name"])
    rdx["__join_name"] = _match_text(rdx["Name"])
    # Preserve the existing exact join semantics: location values are used as supplied.
    yardi["__join_location"] = yardi["location_name"].astype("string").fillna("")
    rdx["__join_location"] = rdx["location_name"].astype("string").fillna("")
    # Unknown mapped residences receive side-specific keys and cannot accidentally match.
    yardi["__join_residence"] = yardi["LocationMapping.Standardized Location"].astype("string")
    rdx["__join_residence"] = rdx["LocationMapping.Standardized Location"].astype("string")
    yardi_unknown = yardi["__join_residence"].isna()
    rdx_unknown = rdx["__join_residence"].isna()
    yardi.loc[yardi_unknown, "__join_residence"] = [
        f"__UNMAPPED_YARDI_{i}" for i in yardi.index[yardi_unknown]
    ]
    rdx.loc[rdx_unknown, "__join_residence"] = [
        f"__UNMAPPED_RDX_{i}" for i in rdx.index[rdx_unknown]
    ]
    return yardi, rdx, join_columns


def _exact_reconciliation_details(
    phase1: pd.DataFrame,
    phase2: pd.DataFrame,
    mapping: dict[str, str],
    log: logging.Logger,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Return exact output plus source rows needed only by the experiment."""
    yardi, rdx, join_columns = _prepare_reconciliation_sources(phase1, phase2, mapping, log)
    duplicate_rdx_keys = int(rdx.duplicated(join_columns, keep=False).sum())
    if duplicate_rdx_keys:
        log.warning(
            "Phase 2 contains %d rows with duplicate three-key join values; all matches will be retained",
            duplicate_rdx_keys,
        )

    rdx_keys = rdx[join_columns + ["__rdx_row_id"]].copy()
    rdx_keys["__rdx_match"] = True
    merged = yardi.merge(rdx_keys, on=join_columns, how="left", sort=False, validate="many_to_many")
    merged["Filtered_Status"] = merged["__rdx_match"].map({True: "Present"}).fillna("Missing")
    result = merged[OUTPUT_COLUMNS + ["__phase1_row_id", "__rdx_row_id"]].copy()

    present = int(result["Filtered_Status"].eq("Present").sum())
    missing = int(result["Filtered_Status"].eq("Missing").sum())
    log.info("Reconciliation rows: %d; Present: %d; Missing: %d", len(result), present, missing)
    if len(result) < len(yardi):
        raise AssertionError("Left join lost Phase 1 rows")
    return result, yardi, rdx


def reconcile_dataframes(
    phase1: pd.DataFrame,
    phase2: pd.DataFrame,
    mapping: dict[str, str],
    *,
    logger: logging.Logger | None = None,
) -> pd.DataFrame:
    """Normalize residence/name join keys and left-join RDX onto Yardi."""
    exact, _, _ = _exact_reconciliation_details(phase1, phase2, mapping, logger or logging.getLogger(__name__))
    return exact[OUTPUT_COLUMNS].copy()


def _fallback_name_normalize(value: object) -> str:
    if pd.isna(value):
        return ""
    decomposed = unicodedata.normalize("NFKD", str(value))
    unaccented = "".join(character for character in decomposed if not unicodedata.combining(character))
    return re.sub(r"\s+", " ", unaccented.casefold()).strip()


def _prefix_for_truncated_name(name: object, minimum_characters: int) -> str | None:
    cleaned = _clean_text(pd.Series([name])).iloc[0]
    truncated = re.search(r"(?:…|\.{3})\s*$", str(cleaned))
    if not truncated:
        return None
    prefix = _fallback_name_normalize(str(cleaned)[:truncated.start()])
    significant_length = sum(character.isalnum() for character in prefix)
    return prefix if significant_length >= minimum_characters else None


def _allocate_comparison_path(output_path: Path) -> Path:
    if not output_path.exists():
        return output_path
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = output_path.with_name(f"{output_path.stem}_{timestamp}{output_path.suffix}")
    counter = 1
    while candidate.exists():
        candidate = output_path.with_name(f"{output_path.stem}_{timestamp}_{counter:02d}{output_path.suffix}")
        counter += 1
    return candidate


def experimental_reconcile_dataframes(
    phase1: pd.DataFrame,
    phase2: pd.DataFrame,
    mapping: dict[str, str],
    *,
    min_prefix_characters: int = 10,
    fuzzy_min_score: float = 80,
    fuzzy_strong_score: float = 90,
    ambiguity_gap: float = 5,
    apply_high_confidence: bool = False,
    logger: logging.Logger | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """Build comparison views and optionally promote safe scores above 90."""
    from rapidfuzz import fuzz

    if min_prefix_characters < 1:
        raise ValueError("Minimum prefix length must be at least 1")
    if not 0 <= fuzzy_min_score <= 100 or not 0 <= fuzzy_strong_score <= 100:
        raise ValueError("Fuzzy score thresholds must be between 0 and 100")
    if fuzzy_strong_score < fuzzy_min_score:
        raise ValueError("Strong fuzzy threshold must be greater than or equal to the minimum score")
    if not 0 <= ambiguity_gap <= 100:
        raise ValueError("Ambiguity gap must be between 0 and 100")

    log = logger or logging.getLogger(__name__)
    exact, yardi, rdx = _exact_reconciliation_details(phase1, phase2, mapping, log)
    original = exact[OUTPUT_COLUMNS].copy()
    enhanced = original.copy()
    enhanced["Match_Method"] = exact["Filtered_Status"].map({"Present": "Exact", "Missing": "No Candidate Found"})
    enhanced["Match_Score"] = exact["Filtered_Status"].map({"Present": 100.0})
    rdx_names = rdx.set_index("__rdx_row_id")["Name"].to_dict()
    enhanced["Matched_RDX_Name"] = exact["__rdx_row_id"].map(rdx_names)
    enhanced["Review_Required"] = exact["Filtered_Status"].eq("Missing")
    enhanced["Original_Filtered_Status"] = exact["Filtered_Status"]
    enhanced["Suggested_Filtered_Status"] = exact["Filtered_Status"]

    yardi_by_id = yardi.set_index("__phase1_row_id", drop=False)
    rdx_by_id = rdx.set_index("__rdx_row_id", drop=False)
    yardi_fallback_names = yardi["Name"].map(_fallback_name_normalize)
    rdx_fallback_names = rdx["Name"].map(_fallback_name_normalize)
    fallback_rows: dict[int, dict[str, object]] = {}
    candidate_edges: list[dict[str, object]] = []
    no_candidate_ids: list[int] = []

    missing_ids = sorted(set(exact.loc[exact["Filtered_Status"].eq("Missing"), "__phase1_row_id"].astype(int)))
    for yardi_id in missing_ids:
        resident = yardi_by_id.loc[yardi_id]
        eligible = rdx.loc[
            rdx["__join_location"].eq(resident["__join_location"])
            & rdx["__join_residence"].eq(resident["__join_residence"])
        ]
        yardi_name = resident["Name"]
        prefix = _prefix_for_truncated_name(yardi_name, min_prefix_characters)
        candidates: list[dict[str, object]] = []
        candidate_method: str | None = None

        if prefix:
            prefix_ids = eligible.index[
                eligible.index.to_series().map(rdx_fallback_names).str.startswith(prefix, na=False)
            ].tolist()
            if prefix_ids:
                candidate_method = "Truncated Prefix" if len(prefix_ids) == 1 else "Ambiguous Prefix"
                candidates = [
                    {"rdx_id": int(rdx.loc[index, "__rdx_row_id"]), "score": 100.0}
                    for index in prefix_ids
                ]

        if not candidates:
            normalized_yardi_name = yardi_fallback_names.iloc[yardi_id]
            if normalized_yardi_name:
                scored: list[dict[str, object]] = []
                for index in eligible.index:
                    normalized_rdx_name = rdx_fallback_names.iloc[index]
                    if not normalized_rdx_name:
                        continue
                    score = max(
                        fuzz.ratio(normalized_yardi_name, normalized_rdx_name),
                        fuzz.token_sort_ratio(normalized_yardi_name, normalized_rdx_name),
                    )
                    if score >= fuzzy_min_score:
                        scored.append({"rdx_id": int(rdx.loc[index, "__rdx_row_id"]), "score": float(score)})
                scored.sort(key=lambda candidate: (-float(candidate["score"]), int(candidate["rdx_id"])))
                if scored:
                    candidate_method = "Fuzzy"
                    candidates = scored

        if not candidates:
            no_candidate_ids.append(yardi_id)
            fallback_rows[yardi_id] = {
                "method": "No Candidate Found", "score": None, "rdx_name": "",
                "suggested_status": "Missing", "candidate_count": 0,
                "ambiguous": False, "kind": "none",
            }
            continue

        kind = "prefix" if candidate_method in {"Truncated Prefix", "Ambiguous Prefix"} else "fuzzy"
        scores = [float(candidate["score"]) for candidate in candidates]
        is_ambiguous = (
            len(candidates) > 1
            and (kind == "prefix" or scores[0] - scores[1] <= ambiguity_gap)
        )
        ranked_candidates = sorted(
            candidates,
            key=lambda candidate: (
                -float(candidate["score"]) if kind == "fuzzy" else 0,
                _fallback_name_normalize(rdx_by_id.loc[int(candidate["rdx_id"]), "Name"]),
                int(candidate["rdx_id"]),
            ),
        )
        fallback_rows[yardi_id] = {
            "method": candidate_method or "Fuzzy",
            "score": max(scores),
            "rdx_name": "",
            "suggested_status": "Needs Review",
            "candidate_count": len(ranked_candidates),
            "ambiguous": is_ambiguous,
            "kind": kind,
        }
        for rank, candidate in enumerate(ranked_candidates, start=1):
            candidate_edges.append({
                "yardi_id": yardi_id,
                "rdx_id": int(candidate["rdx_id"]),
                "score": float(candidate["score"]),
                "rank": rank,
                "method": candidate_method or "Fuzzy",
                "kind": kind,
                "candidate_count": len(ranked_candidates),
                "ambiguous": is_ambiguous,
            })

    edges_by_yardi: dict[int, list[dict[str, object]]] = {}
    for edge in candidate_edges:
        edges_by_yardi.setdefault(int(edge["yardi_id"]), []).append(edge)

    # Detect a candidate suggested for more than one distinct Yardi source row,
    # including rows already linked by the exact pass.
    rdx_owners: dict[int, set[int]] = {}
    exact_matches = exact.loc[exact["Filtered_Status"].eq("Present")]
    for row in exact_matches[["__phase1_row_id", "__rdx_row_id"]].itertuples(index=False, name=None):
        yardi_id, rdx_id = int(row[0]), int(row[1])
        rdx_owners.setdefault(rdx_id, set()).add(yardi_id)
    for edge in candidate_edges:
        rdx_owners.setdefault(int(edge["rdx_id"]), set()).add(int(edge["yardi_id"]))
    conflict_rdx_ids = {rdx_id for rdx_id, owners in rdx_owners.items() if len(owners) > 1}
    conflict_yardi_ids = {
        int(edge["yardi_id"]) for edge in candidate_edges if int(edge["rdx_id"]) in conflict_rdx_ids
    }
    for yardi_id in conflict_yardi_ids:
        fallback_rows[yardi_id]["ambiguous"] = True

    auto_promoted_ids: set[int] = set()
    promoted_rdx_ids: dict[int, int] = {}
    if apply_high_confidence:
        for yardi_id, edges in edges_by_yardi.items():
            suggestion = fallback_rows[yardi_id]
            best_edge = min(edges, key=lambda edge: int(edge["rank"]))
            if (
                float(best_edge["score"]) > 90
                and not bool(suggestion["ambiguous"])
                and yardi_id not in conflict_yardi_ids
                and int(best_edge["rdx_id"]) not in conflict_rdx_ids
            ):
                auto_promoted_ids.add(yardi_id)
                promoted_rdx_ids[yardi_id] = int(best_edge["rdx_id"])
                suggestion["suggested_status"] = "Present"
                suggestion["rdx_name"] = rdx_by_id.loc[int(best_edge["rdx_id"]), "Name"]

    review_rows: list[dict[str, object]] = []
    for edge in candidate_edges:
        if int(edge["yardi_id"]) in auto_promoted_ids:
            continue
        yardi_row = yardi_by_id.loc[int(edge["yardi_id"])]
        rdx_row = rdx_by_id.loc[int(edge["rdx_id"])]
        edge_conflict = int(edge["rdx_id"]) in conflict_rdx_ids
        if edge_conflict:
            confidence = "Conflict"
        elif bool(edge["ambiguous"]):
            confidence = "Ambiguous"
        elif edge["kind"] == "prefix" or float(edge["score"]) >= fuzzy_strong_score:
            confidence = "Strong"
        else:
            confidence = "Possible"
        review_rows.append({
            "Yardi Name": yardi_row["Name"],
            "RDX Candidate Name": rdx_row["Name"],
            "Yardi Location": yardi_row["location_name"],
            "RDX Location": rdx_row["location_name"],
            "Standardized Residence": yardi_row["LocationMapping.Standardized Location"],
            "Match Method": edge["method"],
            "Match Score": edge["score"],
            "Candidate Rank": edge["rank"],
            "Candidate Count": edge["candidate_count"],
            "Match Confidence": confidence,
            "Review Required": True,
            "Suggested Status": "Needs Review",
            "Original Filtered_Status": "Missing",
        })
    for yardi_id in no_candidate_ids:
        yardi_row = yardi_by_id.loc[yardi_id]
        review_rows.append({
            "Yardi Name": yardi_row["Name"],
            "RDX Candidate Name": "",
            "Yardi Location": yardi_row["location_name"],
            "RDX Location": "",
            "Standardized Residence": yardi_row["LocationMapping.Standardized Location"],
            "Match Method": "No Candidate Found",
            "Match Score": None,
            "Candidate Rank": 0,
            "Candidate Count": 0,
            "Match Confidence": "None",
            "Review Required": True,
            "Suggested Status": "Missing",
            "Original Filtered_Status": "Missing",
        })

    exact_ids = exact["__phase1_row_id"].astype(int)
    for yardi_id, suggestion in fallback_rows.items():
        row_mask = exact_ids.eq(yardi_id)
        if suggestion["suggested_status"] == "Present":
            enhanced.loc[row_mask, "Filtered_Status"] = "Present"
            enhanced.loc[row_mask, "Suggested_Filtered_Status"] = "Present"
            enhanced.loc[row_mask, "Match_Method"] = suggestion["method"]
            enhanced.loc[row_mask, "Match_Score"] = suggestion["score"]
            enhanced.loc[row_mask, "Review_Required"] = False
            enhanced.loc[row_mask, "Matched_RDX_Name"] = suggestion["rdx_name"]
        elif suggestion["suggested_status"] == "Needs Review":
            enhanced.loc[row_mask, "Filtered_Status"] = "Needs Review"
            enhanced.loc[row_mask, "Suggested_Filtered_Status"] = "Needs Review"
            enhanced.loc[row_mask, "Match_Method"] = suggestion["method"]
            enhanced.loc[row_mask, "Match_Score"] = suggestion["score"]
            enhanced.loc[row_mask, "Review_Required"] = True
            edges = edges_by_yardi.get(yardi_id, [])
            if (
                edges
                and not bool(suggestion["ambiguous"])
                and yardi_id not in conflict_yardi_ids
                and not any(int(edge["rdx_id"]) in conflict_rdx_ids for edge in edges[:1])
            ):
                enhanced.loc[row_mask, "Matched_RDX_Name"] = rdx_by_id.loc[int(edges[0]["rdx_id"]), "Name"]
            else:
                enhanced.loc[row_mask, "Matched_RDX_Name"] = ""
        else:
            enhanced.loc[row_mask, "Match_Method"] = "No Candidate Found"

    enhanced = enhanced[OUTPUT_COLUMNS + DIAGNOSTIC_COLUMNS].copy()
    review = pd.DataFrame(review_rows, columns=REVIEW_COLUMNS)

    original_status_by_id = exact.groupby("__phase1_row_id", sort=False)["Filtered_Status"].first()
    enhanced_status_by_id = pd.Series(
        {yardi_id: str(row["suggested_status"])
         for yardi_id, row in fallback_rows.items()},
        dtype="string",
    )
    for yardi_id, status in original_status_by_id.items():
        if status == "Present":
            enhanced_status_by_id.loc[int(yardi_id)] = "Present"
        elif int(yardi_id) not in enhanced_status_by_id.index:
            enhanced_status_by_id.loc[int(yardi_id)] = "Missing"

    original_present = int(original_status_by_id.eq("Present").sum())
    original_missing = int(original_status_by_id.eq("Missing").sum())
    prefix_ids = {yardi_id for yardi_id, row in fallback_rows.items() if row["kind"] == "prefix"}
    fuzzy_ids = {yardi_id for yardi_id, row in fallback_rows.items() if row["kind"] == "fuzzy"}
    possible_ids = prefix_ids | fuzzy_ids
    ambiguous_ids = {
        yardi_id for yardi_id, row in fallback_rows.items()
        if bool(row["ambiguous"]) or yardi_id in conflict_yardi_ids
    }
    needs_review_count = int(enhanced_status_by_id.eq("Needs Review").sum())
    remaining_missing = int(enhanced_status_by_id.eq("Missing").sum())
    identified_pct = (100.0 * len(possible_ids) / original_missing) if original_missing else 0.0
    summary_values: list[object] = [
        len(phase1), original_present, original_missing, original_present, len(auto_promoted_ids),
        len(prefix_ids), len(fuzzy_ids), len(ambiguous_ids), needs_review_count,
        remaining_missing, round(identified_pct, 2),
    ]
    summary = pd.DataFrame({"Metric": SUMMARY_METRICS, "Value": summary_values})

    log.info(
        "Experimental matching summary: exact=%d; fallback candidates=%d; promoted=%d; needs_review=%d; remaining_missing=%d",
        original_present, len(possible_ids), len(auto_promoted_ids), needs_review_count, remaining_missing,
    )
    return original, enhanced, review, summary


def write_report(report: pd.DataFrame, output_path: Path) -> Path:
    if report.columns.tolist() != OUTPUT_COLUMNS:
        raise ValueError("Reconciliation report columns do not match the required output schema")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    staging: Path | None = None
    try:
        staging = output_path.with_name(f".{output_path.stem}.{uuid.uuid4().hex}.staging.xlsx")
        with pd.ExcelWriter(staging, engine="openpyxl") as writer:
            report.to_excel(writer, sheet_name="Reconciliation", index=False)
        check = pd.read_excel(staging, sheet_name="Reconciliation", dtype="string")
        if check.columns.tolist() != OUTPUT_COLUMNS or len(check) != len(report):
            raise RuntimeError("Staged reconciliation workbook failed header or row-count validation")
        os.replace(staging, output_path)
        staging = None
    finally:
        if staging is not None and staging.exists():
            staging.unlink()
    return output_path


def write_comparison_report(
    original: pd.DataFrame,
    enhanced: pd.DataFrame,
    review: pd.DataFrame,
    summary: pd.DataFrame,
    output_path: Path,
) -> Path:
    expected_enhanced = OUTPUT_COLUMNS + DIAGNOSTIC_COLUMNS
    frames = {
        "Original Results": (original, OUTPUT_COLUMNS),
        "Enhanced Results": (enhanced, expected_enhanced),
        "Match Review": (review, REVIEW_COLUMNS),
        "Summary": (summary, ["Metric", "Value"]),
    }
    for sheet_name, (frame, columns) in frames.items():
        if frame.columns.tolist() != columns:
            raise ValueError(f"{sheet_name} columns do not match the required schema")

    output_path = _allocate_comparison_path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    staging: Path | None = None
    try:
        staging = output_path.with_name(f".{output_path.stem}.{uuid.uuid4().hex}.staging.xlsx")
        with pd.ExcelWriter(staging, engine="openpyxl") as writer:
            for sheet_name, (frame, _) in frames.items():
                frame.to_excel(writer, sheet_name=sheet_name, index=False)
                worksheet = writer.sheets[sheet_name]
                worksheet.freeze_panes = "A2"
                worksheet.auto_filter.ref = worksheet.dimensions
                for cells in worksheet.columns:
                    column_letter = cells[0].column_letter
                    max_content = max((len(str(cell.value or "")) for cell in cells), default=0)
                    worksheet.column_dimensions[column_letter].width = min(max(max_content + 2, 12), 48)

        check = pd.ExcelFile(staging, engine="openpyxl")
        try:
            sheet_names = check.sheet_names
        finally:
            check.close()
        if sheet_names != COMPARISON_SHEETS:
            raise RuntimeError(f"Comparison workbook sheets are incorrect: {sheet_names}")
        for sheet_name, (frame, columns) in frames.items():
            reloaded = pd.read_excel(staging, sheet_name=sheet_name, dtype="string", engine="openpyxl")
            if reloaded.columns.tolist() != columns or len(reloaded) != len(frame):
                raise RuntimeError(f"Comparison workbook validation failed for {sheet_name}")
        os.replace(staging, output_path)
        staging = None
    finally:
        if staging is not None and staging.exists():
            staging.unlink()
    return output_path


def run_reconciliation(
    phase1_path: Path,
    phase2_path: Path,
    mapping_path: Path,
    output_path: Path,
    *,
    logger: logging.Logger | None = None,
) -> pd.DataFrame:
    log = logger or logging.getLogger(__name__)
    if not phase1_path.is_file():
        raise FileNotFoundError(f"Phase 1 workbook not found: {phase1_path}")
    if not phase2_path.is_file():
        raise FileNotFoundError(f"Phase 2 CSV not found: {phase2_path}")
    mapping = read_mapping(mapping_path)
    phase1 = pd.read_excel(phase1_path, sheet_name="Consolidated", dtype="string", engine="openpyxl")
    phase2 = pd.read_csv(phase2_path, dtype="string", keep_default_na=False, encoding="utf-8-sig")
    log.info("Phase 1 source: %s (%d records)", phase1_path, len(phase1))
    log.info("Phase 2 source: %s (%d records)", phase2_path, len(phase2))
    report = reconcile_dataframes(phase1, phase2, mapping, logger=log)
    write_report(report, output_path)
    log.info("Phase 3 report written: %s", output_path)
    return report


def run_experimental_reconciliation(
    phase1_path: Path,
    phase2_path: Path,
    mapping_path: Path,
    output_path: Path,
    *,
    min_prefix_characters: int = 10,
    fuzzy_min_score: float = 80,
    fuzzy_strong_score: float = 90,
    ambiguity_gap: float = 5,
    apply_high_confidence: bool = False,
    production_output_path: Path | None = None,
    logger: logging.Logger | None = None,
) -> Path:
    log = logger or logging.getLogger(__name__)
    if apply_high_confidence and production_output_path is None:
        raise ValueError("A production output path is required when applying high-confidence matches")
    if (
        apply_high_confidence
        and production_output_path is not None
        and production_output_path.resolve() == output_path.resolve()
    ):
        raise ValueError("Comparison and production workbooks must use different output paths")
    if not phase1_path.is_file():
        raise FileNotFoundError(f"Phase 1 workbook not found: {phase1_path}")
    if not phase2_path.is_file():
        raise FileNotFoundError(f"Phase 2 CSV not found: {phase2_path}")
    mapping = read_mapping(mapping_path)
    phase1 = pd.read_excel(phase1_path, sheet_name="Consolidated", dtype="string", engine="openpyxl")
    phase2 = pd.read_csv(phase2_path, dtype="string", keep_default_na=False, encoding="utf-8-sig")
    log.info("Phase 1 source: %s (%d records)", phase1_path, len(phase1))
    log.info("Phase 2 source: %s (%d records)", phase2_path, len(phase2))
    original, enhanced, review, summary = experimental_reconcile_dataframes(
        phase1,
        phase2,
        mapping,
        min_prefix_characters=min_prefix_characters,
        fuzzy_min_score=fuzzy_min_score,
        fuzzy_strong_score=fuzzy_strong_score,
        ambiguity_gap=ambiguity_gap,
        apply_high_confidence=apply_high_confidence,
        logger=log,
    )
    comparison_path = write_comparison_report(original, enhanced, review, summary, output_path)
    log.info("Experimental comparison workbook written: %s", comparison_path)
    if apply_high_confidence:
        production = enhanced[OUTPUT_COLUMNS].copy()
        # The production report changes only Missing records with a unique,
        # non-ambiguous, non-conflicting fallback score strictly above 90.
        production["Filtered_Status"] = enhanced["Original_Filtered_Status"]
        score = pd.to_numeric(enhanced["Match_Score"], errors="coerce")
        promote = (
            enhanced["Original_Filtered_Status"].eq("Missing")
            & enhanced["Suggested_Filtered_Status"].eq("Present")
            & score.gt(90)
        )
        production.loc[promote, "Filtered_Status"] = "Present"
        write_report(production, production_output_path)
        log.info("High-confidence reconciliation report written: %s", production_output_path)
    return comparison_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="Processing Monday in YYYY-MM-DD format; defaults to latest due Monday")
    parser.add_argument("--phase1", type=Path, help="Override the dated Phase 1 workbook path")
    parser.add_argument("--phase2", type=Path, help="Override the dated Phase 2 CSV path")
    parser.add_argument("--mapping", type=Path, help="Override the residence mapping CSV path")
    parser.add_argument("--output", type=Path, help="Override the final workbook path")
    parser.add_argument(
        "--experimental-matching",
        action="store_true",
        help="Create a separate exact-versus-fallback comparison workbook",
    )
    parser.add_argument(
        "--apply-high-confidence",
        action="store_true",
        help="Also mark unambiguous, non-conflicting fallback scores strictly above 90 as Present",
    )
    parser.add_argument("--comparison-output", type=Path, help="Override the experimental comparison workbook path")
    parser.add_argument(
        "--min-prefix-characters", type=int, default=10,
        help="Minimum letters/digits in a truncated prefix (default: 10)",
    )
    parser.add_argument(
        "--fuzzy-min-score", type=float, default=80,
        help="Minimum fuzzy score included for review (default: 80)",
    )
    parser.add_argument(
        "--fuzzy-strong-score", type=float, default=90,
        help="Minimum fuzzy score labeled Strong (default: 90)",
    )
    parser.add_argument(
        "--ambiguity-gap", type=float, default=5,
        help="Top-two score difference at or below which candidates are ambiguous (default: 5)",
    )
    args = parser.parse_args(argv)
    if args.apply_high_confidence and not args.experimental_matching:
        parser.error("--apply-high-confidence requires --experimental-matching")
    if args.experimental_matching and args.output and not args.apply_high_confidence:
        parser.error("--output can be used with --experimental-matching only when --apply-high-confidence is set")
    if args.comparison_output and not args.experimental_matching:
        parser.error("--comparison-output requires --experimental-matching")
    try:
        selected_date = date.fromisoformat(args.date) if args.date else None
    except ValueError:
        parser.error("--date must use YYYY-MM-DD format")

    load_local_env(PROJECT_DIR / ".env")
    root_value = os.environ.get("YARDI_AUTOMATION_ROOT", "").strip()
    if not root_value:
        parser.error("YARDI_AUTOMATION_ROOT is not set in the environment or project .env")
    root = Path(root_value).expanduser()
    timezone_name = os.environ.get("YARDI_TIMEZONE", "America/Toronto")
    selected_date = selected_date or latest_monday_on_or_before(datetime.now(ZoneInfo(timezone_name)).date())

    dated_output = root / selected_date.isoformat() / "output"
    phase1_path = args.phase1 or dated_output / f"Yardi_Consolidated_{selected_date.isoformat()}.xlsx"
    phase2_path = args.phase2 or dated_output / "rdx" / f"RDX_Residents_{selected_date.isoformat()}.csv"
    mapping_value = os.environ.get("YARDI_RESIDENCE_MAPPING_FILE", "").strip()
    mapping_path = args.mapping or (Path(mapping_value).expanduser() if mapping_value else root / "location_mapping.csv")
    output_dir_value = os.environ.get("YARDI_PHASE3_OUTPUT_DIR", "").strip()
    output_dir = Path(output_dir_value).expanduser() if output_dir_value else dated_output
    output_path = args.output or output_dir / f"Yardi_Final_Reconciliation_{selected_date.isoformat()}.xlsx"
    comparison_path = args.comparison_output or output_dir / f"Phase3_Matching_Comparison_{selected_date.isoformat()}.xlsx"
    log_path = root / "logs" / f"phase3_{selected_date.isoformat()}.log"
    configure_logging(log_path)
    logger = logging.getLogger("yardi.phase3")
    logger.info("Phase 3 starting for %s", selected_date.isoformat())
    logger.info("Phase 1 input: %s", phase1_path)
    logger.info("Phase 2 input: %s", phase2_path)
    logger.info("Residence mapping: %s", mapping_path)
    try:
        if args.experimental_matching:
            logger.info("Experimental matching enabled")
            if args.apply_high_confidence:
                logger.info("Fallback scores strictly above 90 will be applied to the standard reconciliation workbook")
            else:
                logger.info("Standard reconciliation workbook will not be written")
            logger.info("Comparison workbook base path: %s", comparison_path)
            run_experimental_reconciliation(
                phase1_path,
                phase2_path,
                mapping_path,
                comparison_path,
                min_prefix_characters=args.min_prefix_characters,
                fuzzy_min_score=args.fuzzy_min_score,
                fuzzy_strong_score=args.fuzzy_strong_score,
                ambiguity_gap=args.ambiguity_gap,
                apply_high_confidence=args.apply_high_confidence,
                production_output_path=output_path if args.apply_high_confidence else None,
                logger=logger,
            )
            return 0
        logger.info("Output workbook: %s", output_path)
        report = run_reconciliation(phase1_path, phase2_path, mapping_path, output_path, logger=logger)
        logger.info("Phase 3 complete: %d rows", len(report))
        return 0
    except Exception:
        logger.exception("Phase 3 failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
