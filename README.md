# Yardi Resident Reconciliation

This project extracts the weekly Yardi Resident Status PDFs into three property worksheets and a consolidated worksheet, then exports and filters resident data from the RDX web app. The automation reads and writes locally synchronized OneDrive files; it does not retrieve email or use Microsoft Graph or SharePoint APIs.

## Project setup

From the project directory, create the virtual environment and install dependencies if needed:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

The project-local `.env` is gitignored and contains the local `YARDI_AUTOMATION_ROOT`. `.env.example` documents the required settings without personal paths. The runner reads `.env` with standard-library code; environment variables already set by Windows take precedence.

## Phase 1 processor

To process three PDFs manually:

```powershell
.\.venv\Scripts\python.exe process_yardi.py `
  "C:\path\to\property1.pdf" `
  "C:\path\to\property2.pdf" `
  "C:\path\to\property3.pdf"
```

The default output is `output/Yardi_Resident_Reconciliation_Phase1.xlsx`; logs go to `logs/phase1_processing.log`. Use `--output` and `--log` to change those paths. The PDF extraction logic is in `process_yardi.py`; the weekly runner imports `process_pdfs()` from that module instead of duplicating extraction.

The supplied reports have selectable text, no detectable table grid, a wrapped repeated header, and landscape pages rotated 90°. Extraction uses measured character positions so adjacent text without a space stays in its proper column. Each page row count and the consolidated count are logged and validated. Some values are clipped in the source PDFs with ellipses; the processor preserves their displayed text.

## Phase 2 — RDX resident export

The User Manager page is **People & Access → User Manager** at:

```text
https://resident-experience-v-3-dev.replit.app/user-manager
```

The runner exports the **Resident** and **Non-active Resident** CSVs from the page's **Export accounts (CSV)** section. It stores the raw files and combined Phase 2 CSV in the Monday's dated output folder:

```text
<YARDI_AUTOMATION_ROOT>/YYYY-MM-DD/output/rdx/
├── users_resident.csv
├── users_non_active_resident.csv
└── RDX_Residents_YYYY-MM-DD.csv
```

The combined CSV has `first_name`, `last_name`, `home_residence_name_en`, and `location_name`. Active residents are limited to `Des Mille-Iles`, `Grenadier`, and `Sumach` by residence; non-active residents at `Avondale` are excluded. The active export's `location_name_en` is renamed to `location_name`. The original exports remain unchanged; the combined CSV is staged and validated before it is published.

Playwright is included in `requirements.txt`. The runner uses the installed Google Chrome by default (`YARDI_RDX_BROWSER=chrome`); `msedge` is also supported. It does not need to download a separate browser binary.

The first Phase 2 run is interactive so you can sign in to the RDX app in the Playwright-controlled browser. Its persistent browser profile is stored locally in `.auth/rdx_chromium_profile` and is gitignored; the script does not collect or save your password. Run:

```powershell
.\.venv\Scripts\python.exe phase2_rdx.py --login --date 2026-11-02
```

Complete the normal sign-in in the opened browser. Do not send credentials in chat or put them in `.env`. The script then opens User Manager and performs both exports. Later runs reuse the local session headlessly:

```powershell
.\.venv\Scripts\python.exe phase2_rdx.py
```

Without `--date`, Phase 2 uses the latest Monday in `YARDI_TIMEZONE`; a Tuesday run writes to the previous Monday's folder. `--date` selects a specific Monday. The PowerShell launcher runs Phase 1 first, then starts Phase 2 only if Phase 1 succeeds. If RDX requires a fresh sign-in later, run Phase 2 with `--login` interactively and then rerun the launcher.

## OneDrive batch contract

Power Automate should create a dated folder and write `ready.json` after all three PDF attachments have finished downloading:

```text
<YARDI_AUTOMATION_ROOT>/YYYY-MM-DD/
├── input/
│   ├── Report1.pdf
│   ├── Report2.pdf
│   ├── Report3.pdf
│   └── .keep                 # optional; ignored
├── output/
└── ready.json
```

The completion marker must contain:

```json
{
  "status": "ready",
  "run_date": "2026-11-02",
  "pdf_count": 3
}
```

The date must match the dated folder. The runner ignores non-PDF files in `input`, requires exactly three readable PDFs, checks their sizes and modification times remain stable, and verifies the `%PDF-` signature. A missing folder, input directory, marker, or incomplete synchronization is retried every 30 seconds for up to 30 minutes. A malformed marker or mismatched date/count fails without processing.

## Weekly runner

The local `.env` sets:

```env
YARDI_AUTOMATION_ROOT=<local OneDrive Yardi_Automation folder>
YARDI_TIMEZONE=America/Toronto
YARDI_EXPECTED_PDF_COUNT=3
YARDI_RETRY_INTERVAL_SECONDS=30
YARDI_MAX_WAIT_MINUTES=30
```

Run manually for the latest due Monday batch:

```powershell
.\.venv\Scripts\python.exe weekly_runner.py
```

Run a particular Monday, or force reprocessing of a successful run:

```powershell
.\.venv\Scripts\python.exe weekly_runner.py --date 2026-11-02
.\.venv\Scripts\python.exe weekly_runner.py --date 2026-11-02 --force
```

Without `--date`, the runner selects the most recent Monday on or before today. So a Tuesday manual run or a Task Scheduler run that starts late will process the previous Monday's folder instead of looking for a Tuesday folder. It also finds all visible Monday folders up to that date and processes them oldest first, catching up multiple missed weeks. The latest due Monday is checked even if its folder has not synchronized yet, so the normal retry window applies. If an older folder appears later, the next run will discover it. A non-Monday value supplied explicitly with `--date` is skipped; `--date` is intended for selecting a specific Monday.

A successful report is written atomically to `YYYY-MM-DD/output/Yardi_Consolidated_YYYY-MM-DD.xlsx`. Its adjacent `.status.json` sidecar records source SHA-256 fingerprints and row counts. If the same date has a successful report with unchanged source PDFs, the runner skips it. Changed source PDFs or `--force` trigger reprocessing. Failed attempts are marked `failed` and can be retried; source PDFs are never overwritten or removed. Any staging workbook is kept under a temporary filename and removed after failure.

Logs are written under `<YARDI_AUTOMATION_ROOT>/logs/weekly_automation.log`. The log and success sidecar include execution times, processing date, input path, PDF filenames and validation, records extracted per PDF, consolidated row count, output path, duration, and outcome. Phase 1 processor details are also written to the same weekly log.

## Windows Task Scheduler

Create a task that runs in the signed-in Windows account so it can access the local OneDrive sync folder:

1. Open **Task Scheduler** and choose **Create Task**.
2. On **General**, name it `Yardi Weekly Reconciliation`. Select **Run only when user is logged on**. Leave **Run with highest privileges** unchecked.
3. On **Triggers**, choose **New** → **Weekly**, set **Recur every: 1 week**, select **Monday**, and set **Start: 9:15:00 AM**. Use the computer's configured Eastern local time; Windows applies daylight-saving changes. Power Automate should finish its 9:10 AM download and write the ready marker before this trigger.
4. On **Actions**, choose **Start a program**:
   - **Program/script:** `powershell.exe`
   - **Add arguments:** `-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "<ProjectDirectory>\run_yardi_automation.ps1"`
   - **Start in:** `<ProjectDirectory>`

   Replace `<ProjectDirectory>` with the folder containing this README, `weekly_runner.py`, `phase2_rdx.py`, and `.venv`.
5. On **Conditions**, optionally select **Wake the computer to run this task** if the device should wake from sleep. Leave AC-power restrictions according to how the computer is normally used.
6. On **Settings**, enable **Allow task to be run on demand** and **Run task as soon as possible after a scheduled start is missed**. Save the task and enter the signed-in account password if Windows requests it.

The launcher is [run_yardi_automation.ps1](run_yardi_automation.ps1) in the project directory. It uses `.venv\Scripts\python.exe` and runs Phase 1, Phase 2, then Phase 3 in order. Phase 3 generates the matching comparison workbook and applies eligible high-confidence matches to the final report. It stops if a phase fails, so Phase 3 only runs after both source reports are ready. The existing Task Scheduler action already points to this launcher, so it will pick up these Phase 3 options without changing the scheduled task. After the Playwright session is initialized, the launcher needs no prompts. You can run it manually in PowerShell or right-click the scheduled task and select **Run**. To select a past Monday, invoke the individual runners directly with `--date YYYY-MM-DD` while signed in.

## Phase 3 — resident reconciliation

Phase 3 reads the `Consolidated` sheet from the dated Phase 1 workbook and `RDX_Residents_YYYY-MM-DD.csv` from the same date's `output/rdx` folder. It builds the displayed Phase 2 name as `last_name, first_name`, then left joins RDX onto Yardi using normalized name (case-insensitive, collapsed whitespace), exact `location_name`, and standardized residence. Every Yardi row is retained. Duplicate RDX keys are logged and produce visible repeated matches; unmapped residence values are logged, left blank in the standardized-location output, and cannot match.

The residence crosswalk is `location_mapping.csv` in the automation root. It has `Original Location` and `Standardized Location` columns. The project includes the screenshot's six mappings and the three aliases used for clipped Phase 1 labels; edit the root copy as new source values appear. Set `YARDI_RESIDENCE_MAPPING_FILE` to use a different crosswalk. Set `YARDI_PHASE3_OUTPUT_DIR` to change the report directory (the default is the dated `output` directory).

Run Phase 3 for the latest due Monday, or select a specific batch date:

```powershell
.\.venv\Scripts\python.exe phase3_reconcile.py
.\.venv\Scripts\python.exe phase3_reconcile.py --date 2026-11-02
```

The report is `Yardi_Final_Reconciliation_YYYY-MM-DD.xlsx` with a `Reconciliation` sheet and the required nine output columns. The script validates the input columns, logs row counts and unmapped or duplicate keys, stages the workbook, and checks its headers and row count before replacing the final output. Use `--phase1`, `--phase2`, `--mapping`, or `--output` to override individual paths.

### Experimental fallback matching

Run the experimental comparison without updating the standard report:

```powershell
.\.venv\Scripts\python.exe phase3_reconcile.py --experimental-matching
.\.venv\Scripts\python.exe phase3_reconcile.py --experimental-matching --date 2026-11-02
```

The experiment writes `Phase3_Matching_Comparison_YYYY-MM-DD.xlsx` alongside the dated Phase 3 output. It contains `Original Results`, `Enhanced Results`, `Match Review`, and `Summary` sheets. Candidate details stay on `Match Review`, so they do not add rows to `Enhanced Results`. If a comparison workbook for that date already exists, the new run gets a timestamped filename and the earlier workbook is kept.

To also update the standard final report, add `--apply-high-confidence`:

```powershell
.\.venv\Scripts\python.exe phase3_reconcile.py --experimental-matching --apply-high-confidence
```

Only an unambiguous, non-conflicting fallback with `Match_Score > 90` is marked `Present` in `Yardi_Final_Reconciliation_YYYY-MM-DD.xlsx`. A score of exactly 90 does not qualify. Ambiguous prefix/fuzzy candidates and a Phase 2 candidate proposed for multiple Yardi residents are not promoted. Other unmatched records remain `Missing` in the final report and remain visible for review in the comparison workbook. The comparison workbook records promoted statuses in `Enhanced Results`; the standard report keeps its original nine columns. The scheduled PowerShell launcher passes both flags automatically.

The default truncated-prefix minimum is 10 letters or digits after Unicode and accent normalization. Fuzzy scores use the higher of RapidFuzz `ratio` and `token_sort_ratio`; scores of 80 or above are review candidates, scores of 90 or above are labeled Strong, and candidates whose top two scores are within 5 points are marked Ambiguous. Adjust these experimental values with `--min-prefix-characters`, `--fuzzy-min-score`, `--fuzzy-strong-score`, and `--ambiguity-gap`. Automatic promotion still uses the fixed strict `> 90` rule above.

If the computer is asleep, enable the wake setting or Task Scheduler will run the missed task after resume when the missed-start option is enabled. If it is powered off, no task can run; Windows can start the missed task after the computer is turned on. A late run automatically selects the most recent Monday and catches up older Monday folders that are present, so you can also run the launcher manually on Tuesday or later. If OneDrive has not synchronized the batch by the time the runner starts, it waits and retries for up to 30 minutes. If the marker or PDFs are still unavailable at timeout, it logs failure and does not create a report; rerun the task after sync finishes.

## Validation

The test suite covers a missing dated folder, incomplete PDF batch, invalid and missing ready markers, duplicate execution, non-Monday behavior, and a real-PDF integration run. The integration test copies the three sample PDFs to a temporary folder, generates output there, and compares all worksheets and values with the verified Phase 1 workbook. To enable it, set `YARDI_SAMPLE_PDF_DIR` to a local folder containing exactly those three sample PDFs and run:

```powershell
$env:YARDI_SAMPLE_PDF_DIR = "C:\path\to\sample-pdfs"
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
