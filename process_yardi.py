"""Extract and consolidate the weekly Yardi Resident Status PDFs (Phase 1)."""

from __future__ import annotations

import argparse
import logging
import re
from collections import defaultdict
from pathlib import Path
from typing import Callable

import pandas as pd
import pdfplumber


# Left edges measured from the supplied landscape PDF reports. The report has
# no grid lines, so words are assigned to fixed x-coordinate bands.
COLUMN_STARTS = [27, 66, 106, 145, 232, 271, 311, 351, 437, 524, 574, 624, 674, 724, 774, 824, 874, 924]
HEADERS = [
    "Property #", "Property name", "Resident Code", "Resident Name", "Unit Code",
    "Unit Care Level", "Resident Care Level", "Contract Type", "Status", "Date",
    "Rate End Date", "Notice Date", "Date_3", "Billing End Date", "Move Out Reason",
    "Prospect Status", "Resident EFT Set Up", "Date Lease Received",
]
RENAME_COLUMNS = {
    "Property name": "home_residence_name_en",
    "Date": "MoveIn Date",
    "Date_3": "MoveOut Date",
    "Unit Code": "location_name",
}
PROPERTY_CODE = re.compile(r"^\d{5}$")


def configure_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(log_path, encoding="utf-8"), logging.StreamHandler()],
        force=True,
    )


def extract_resident_rows(pdf_path: Path) -> tuple[list[list[str]], set[str], int, int, list[str]]:
    """Return rows, property labels, page count, text size, and report preamble."""
    rows: list[list[str]] = []
    property_labels: set[str] = set()
    pages_with_text = 0
    preamble_rows: list[str] = []

    with pdfplumber.open(pdf_path) as pdf:
        for page_number, page in enumerate(pdf.pages, start=1):
            words = page.extract_words(x_tolerance=1, y_tolerance=2, keep_blank_chars=False)
            if words:
                pages_with_text += 1
            if page_number == 1:
                lines = (page.extract_text() or "").splitlines()
                if len(lines) < 6:
                    raise ValueError(f"{pdf_path.name}: report title, criteria, and wrapped header were not found")
                # The source's multi-line heading is collapsed into one
                # logical header later; its final two physical lines are one
                # continuation in the five-row preamble representation.
                preamble_rows = lines[:5] + [" ".join(lines[5:6])]
                preamble_rows = preamble_rows[:4] + [" ".join(preamble_rows[4:])]

            by_baseline: dict[float, list[dict]] = defaultdict(list)
            for word in words:
                by_baseline[round(float(word["top"]), 1)].append(word)

            page_rows = 0
            page_chars = page.chars
            for top, line_words in sorted(by_baseline.items()):
                if top < 82:
                    continue  # report title, filter criteria, and wrapped column headings
                line_words.sort(key=lambda word: float(word["x0"]))
                first_word = next((word["text"] for word in line_words if float(word["x0"]) < COLUMN_STARTS[1]), "")
                if not PROPERTY_CODE.fullmatch(first_word):
                    continue

                # Split at column boundaries using character coordinates.
                # Some PDFs omit a whitespace glyph between a resident name
                # and the following unit code, which word extraction combines.
                cells = [[] for _ in HEADERS]
                for char in page_chars:
                    if abs(float(char["top"]) - top) > 2 or float(char["x0"]) < COLUMN_STARTS[0]:
                        continue
                    x0 = float(char["x0"])
                    snapped = [i for i, start in enumerate(COLUMN_STARTS) if abs(x0 - start) <= 1.5]
                    band = snapped[0] if snapped else next(
                        (i for i, start in reversed(list(enumerate(COLUMN_STARTS))) if x0 >= start), None
                    )
                    if band is not None:
                        cells[band].append((x0, char["text"]))

                first_cell = "".join(char for _, char in cells[0]).strip()
                if not PROPERTY_CODE.fullmatch(first_cell):
                    continue  # page footer and non-resident lines
                row = [re.sub(r"\s+", " ", "".join(char for _, char in sorted(cell))).strip() for cell in cells]
                rows.append(row)
                if row[1]:
                    property_labels.add(row[1])
                page_rows += 1
            logging.info("%s page %d: extracted %d resident rows", pdf_path.name, page_number, page_rows)

        text_chars = sum(len(page.extract_text() or "") for page in pdf.pages)
        page_count = len(pdf.pages)

    if pages_with_text != page_count or text_chars == 0:
        raise ValueError(f"{pdf_path.name}: selectable text missing on one or more pages; OCR is not configured")
    return rows, property_labels, page_count, text_chars, preamble_rows


def normalize_dataset(rows: list[list[str]], preamble_rows: list[str]) -> pd.DataFrame:
    """Apply the requested five-row preamble removal and header promotion.

    PDF text has a four-line wrapped header. It is normalized into one logical
    header row before the requested five report-preamble rows are removed.
    """
    if len(preamble_rows) != 5:
        raise ValueError("Expected five normalized report preamble rows")
    raw_grid = [[line, *([""] * (len(HEADERS) - 1))] for line in preamble_rows]
    raw_grid.append(HEADERS.copy())
    raw_grid.extend(rows)
    remaining = raw_grid[5:]
    promoted_headers = remaining[0]
    data_rows = remaining[1:]
    if promoted_headers != HEADERS:
        raise ValueError("Normalized PDF header differs from the expected Yardi schema")
    frame = pd.DataFrame(data_rows, columns=promoted_headers, dtype="string")
    return frame.rename(columns=RENAME_COLUMNS)


def safe_sheet_name(name: str, used: set[str]) -> str:
    cleaned = re.sub(r"[\\/*?:\[\]]", " ", name).strip().strip("'") or "Property"
    base = cleaned[:31]
    candidate, suffix = base, 2
    while candidate.casefold() in {item.casefold() for item in used}:
        tail = f" ({suffix})"
        candidate = base[: 31 - len(tail)] + tail
        suffix += 1
    used.add(candidate)
    return candidate


def process_pdfs(
    pdf_paths: list[Path],
    output_path: Path,
    log_path: Path,
    metrics_callback: Callable[[Path, int], None] | None = None,
) -> Path:
    configure_logging(log_path)
    if len(pdf_paths) != 3:
        raise ValueError(f"Expected exactly three PDFs, received {len(pdf_paths)}")
    missing = [str(path) for path in pdf_paths if not path.is_file()]
    if missing:
        raise FileNotFoundError("PDF file(s) not found: " + ", ".join(missing))

    property_frames: list[tuple[str, pd.DataFrame, str]] = []
    expected_columns: list[str] | None = None
    expected_header_signature: tuple[str, ...] | None = None
    for pdf_path in pdf_paths:
        rows, labels, pages, text_chars, preamble_rows = extract_resident_rows(pdf_path)
        header_signature = tuple(preamble_rows[2:])
        if expected_header_signature is None:
            expected_header_signature = header_signature
        elif header_signature != expected_header_signature:
            raise ValueError(f"{pdf_path.name}: physical PDF headers differ from the first PDF")
        if len(labels) != 1:
            raise ValueError(f"{pdf_path.name}: expected one unique property name, found {sorted(labels)}")
        if not rows:
            raise ValueError(f"{pdf_path.name}: no resident records extracted")
        frame = normalize_dataset(rows, preamble_rows)
        if expected_columns is None:
            expected_columns = frame.columns.tolist()
        elif frame.columns.tolist() != expected_columns:
            raise ValueError(f"{pdf_path.name}: headers do not match the first PDF")
        required = set(RENAME_COLUMNS.values()) | {"Resident Code", "Resident Name", "Resident Care Level", "Status"}
        absent = sorted(required - set(frame.columns))
        if absent:
            raise ValueError(f"{pdf_path.name}: required columns missing: {absent}")
        if frame["Resident Code"].isna().any() or frame["Resident Code"].str.strip().eq("").any():
            raise ValueError(f"{pdf_path.name}: blank resident code in extracted dataset")
        property_name = next(iter(labels))
        clipped_cells = int(frame.apply(lambda column: column.str.contains(r"\.\.\.", regex=True, na=False)).to_numpy().sum())
        replacement_chars = int(frame.apply(lambda column: column.str.count("\ufffd")).to_numpy().sum())
        if clipped_cells:
            logging.warning("%s: %d extracted values contain source-PDF ellipses", pdf_path.name, clipped_cells)
        if replacement_chars:
            logging.warning("%s: %d extracted replacement characters may indicate PDF font encoding loss", pdf_path.name, replacement_chars)
        property_frames.append((property_name, frame, pdf_path.name))
        if metrics_callback is not None:
            metrics_callback(pdf_path, len(frame))
        logging.info(
            "%s: pages=%d selectable_text_chars=%d property=%r extracted_rows=%d",
            pdf_path.name, pages, text_chars, property_name, len(frame),
        )

    consolidated = pd.concat([frame for _, frame, _ in property_frames], ignore_index=True)
    input_count = sum(len(frame) for _, frame, _ in property_frames)
    if len(consolidated) != input_count:
        raise AssertionError(f"Consolidation count mismatch: {input_count} input vs {len(consolidated)} output")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    used_sheets: set[str] = set()
    with pd.ExcelWriter(output_path, engine="openpyxl") as writer:
        for property_name, frame, pdf_name in property_frames:
            sheet_name = safe_sheet_name(property_name, used_sheets)
            frame.to_excel(writer, sheet_name=sheet_name, index=False)
            logging.info("Workbook sheet %r from %s: %d rows", sheet_name, pdf_name, len(frame))
        consolidated.to_excel(writer, sheet_name="Consolidated", index=False)
    logging.info("Workbook created: %s; consolidated rows=%d", output_path, len(consolidated))
    return output_path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdfs", nargs=3, type=Path, help="Exactly three Yardi PDFs")
    parser.add_argument("--output", type=Path, default=Path("output/Yardi_Resident_Reconciliation_Phase1.xlsx"))
    parser.add_argument("--log", type=Path, default=Path("logs/phase1_processing.log"))
    args = parser.parse_args()
    process_pdfs(args.pdfs, args.output, args.log)


if __name__ == "__main__":
    main()
