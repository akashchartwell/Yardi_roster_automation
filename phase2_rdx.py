"""Export resident CSVs from RDX and prepare the Phase 2 resident dataset."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import tempfile
import uuid
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from weekly_runner import (
    PROJECT_DIR,
    configure_logging,
    latest_monday_on_or_before,
    load_local_env,
)


BASE_URL = "https://resident-experience-v-3-dev.replit.app"
USER_MANAGER_URL = f"{BASE_URL}/user-manager"
ACTIVE_EXPORT_NAME = "users_resident.csv"
NON_ACTIVE_EXPORT_NAME = "users_non_active_resident.csv"
COMBINED_EXPORT_TEMPLATE = "RDX_Residents_{run_date}.csv"
REQUIRED_COLUMNS = ["first_name", "last_name", "home_residence_name_en", "location_name"]
ACTIVE_RESIDENCES = {"des mille-iles", "grenadier", "sumach"}
EXCLUDED_NON_ACTIVE_RESIDENCE = "avondale"


def normalize_location_column(frame: pd.DataFrame, source_name: str) -> pd.DataFrame:
    columns = set(frame.columns)
    if "location_name" not in columns and "location_name_en" in columns:
        frame = frame.rename(columns={"location_name_en": "location_name"})
    missing = sorted(set(REQUIRED_COLUMNS) - set(frame.columns))
    if missing:
        raise ValueError(f"{source_name} is missing required columns: {missing}")
    return frame


def read_source_csv(path: Path) -> pd.DataFrame:
    if not path.is_file():
        raise FileNotFoundError(f"RDX export not found: {path}")
    if path.stat().st_size == 0:
        raise ValueError(f"RDX export is empty: {path}")
    frame = pd.read_csv(path, dtype="string", keep_default_na=False, encoding="utf-8-sig")
    frame.columns = [str(column).strip() for column in frame.columns]
    return frame


def process_rdx_exports(
    active_csv: Path,
    non_active_csv: Path,
    output_csv: Path,
    *,
    logger: logging.Logger | None = None,
) -> pd.DataFrame:
    """Filter and combine the two downloaded exports without altering raw files."""
    log = logger or logging.getLogger(__name__)
    active = normalize_location_column(read_source_csv(active_csv), active_csv.name)
    non_active = normalize_location_column(read_source_csv(non_active_csv), non_active_csv.name)

    active_residence = active["home_residence_name_en"].str.strip().str.casefold()
    active_filtered = active.loc[active_residence.isin(ACTIVE_RESIDENCES), REQUIRED_COLUMNS].copy()

    non_active_residence = non_active["home_residence_name_en"].str.strip().str.casefold()
    non_active_filtered = non_active.loc[
        non_active_residence.ne(EXCLUDED_NON_ACTIVE_RESIDENCE), REQUIRED_COLUMNS
    ].copy()

    combined = pd.concat([active_filtered, non_active_filtered], ignore_index=True)
    log.info("Active resident export rows: %d; retained for target residences: %d", len(active), len(active_filtered))
    log.info("Non-active resident export rows: %d; retained excluding Avondale: %d", len(non_active), len(non_active_filtered))
    log.info("Combined RDX rows: %d", len(combined))

    output_csv.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8-sig", newline="", dir=output_csv.parent,
            prefix=f".{output_csv.stem}.{uuid.uuid4().hex}.staging.", suffix=".csv", delete=False,
        ) as stream:
            temp_path = Path(stream.name)
        combined.to_csv(temp_path, index=False, encoding="utf-8-sig")
        # Validate the staged file before making the final name visible.
        staged = pd.read_csv(temp_path, dtype="string", keep_default_na=False, encoding="utf-8-sig")
        if staged.columns.tolist() != REQUIRED_COLUMNS or len(staged) != len(combined):
            raise RuntimeError("Staged combined RDX CSV failed header or row-count validation")
        os.replace(temp_path, output_csv)
        temp_path = None
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()
    log.info("Combined RDX CSV saved: %s", output_csv)
    return combined


def _download_export(page, button_index: int, target: Path) -> None:
    buttons = page.get_by_role("button", name="Export CSV", exact=True)
    count = buttons.count()
    if count != 5:
        raise RuntimeError(f"User Manager showed {count} Export CSV buttons; expected the five account-type exports")
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.with_name(f".{target.stem}.{uuid.uuid4().hex}.staging.csv")
    try:
        with page.expect_download(timeout=120_000) as download_info:
            buttons.nth(button_index).click()
        download = download_info.value
        download.save_as(str(staging))
        # Parse before publishing the raw export under its stable name.
        read_source_csv(staging)
        os.replace(staging, target)
    finally:
        if staging.exists():
            staging.unlink()


def _describe_page(page) -> str:
    """Return safe navigation diagnostics without logging page contents."""
    try:
        title = page.title()
    except Exception:
        title = "<unavailable>"
    return f"url={page.url!r}, title={title!r}"


def _wait_for_user_manager(page, *, logger: logging.Logger, timeout_ms: int = 60_000) -> None:
    """Wait for the page's main landmark and report useful diagnostics on failure."""
    try:
        page.get_by_role("heading", name="User Manager", exact=True).wait_for(
            state="visible", timeout=timeout_ms
        )
    except Exception as exc:
        raise RuntimeError(
            "Could not confirm the RDX User Manager page after navigation; "
            f"{_describe_page(page)}. The app may have redirected, changed its page layout, "
            "or rejected the saved sign-in session."
        ) from exc


def export_rdx_csvs(
    output_dir: Path,
    *,
    profile_dir: Path,
    login_mode: bool = False,
    login_timeout_seconds: int = 900,
    logger: logging.Logger | None = None,
) -> tuple[Path, Path]:
    """Download the Resident and Non-active Resident CSV exports from User Manager.

    First use must be run with ``login_mode=True``. This opens a local persistent
    Playwright profile for the user to sign in; passwords are not read or stored.
    The profile retains the site's session cookies locally for later scheduled runs.
    """
    log = logger or logging.getLogger(__name__)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Install Playwright in the project venv, then run `python -m playwright install chromium`") from exc

    output_dir.mkdir(parents=True, exist_ok=True)
    active_path = output_dir / ACTIVE_EXPORT_NAME
    non_active_path = output_dir / NON_ACTIVE_EXPORT_NAME
    profile_dir.mkdir(parents=True, exist_ok=True)
    browser_channel = os.environ.get("YARDI_RDX_BROWSER", "chrome")

    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            channel=browser_channel,
            headless=not login_mode,
            accept_downloads=True,
        )
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(BASE_URL, wait_until="domcontentloaded", timeout=60_000)
            page.goto(USER_MANAGER_URL, wait_until="domcontentloaded", timeout=60_000)
            try:
                _wait_for_user_manager(page, logger=log, timeout_ms=15_000)
            except RuntimeError as initial_error:
                if not login_mode:
                    raise RuntimeError(
                        f"{initial_error} Run `phase2_rdx.py --login` interactively to refresh the session. "
                        "A scheduled task running without a signed-in desktop cannot pause for user sign-in."
                    ) from initial_error
                log.warning("User Manager unavailable; allowing interactive sign-in or app loading: %s", _describe_page(page))
                log.info("Complete sign-in or wait for the RDX app to finish loading; Phase 2 will resume automatically")
                try:
                    page.get_by_role("heading", name="User Manager", exact=True).wait_for(
                        state="visible", timeout=login_timeout_seconds * 1000
                    )
                except Exception as exc:
                    raise RuntimeError(
                        "User Manager did not become available after the interactive sign-in wait; "
                        f"{_describe_page(page)}"
                    ) from exc
            page.get_by_role("heading", name="Export accounts (CSV)", exact=True).wait_for(state="visible", timeout=30_000)

            # The currently observed export card order is Administrator, Employee,
            # Resident, Contact, Non-active Resident.
            _download_export(page, 2, active_path)
            log.info("Downloaded RDX Resident export: %s", active_path)
            _download_export(page, 4, non_active_path)
            log.info("Downloaded RDX Non-active Resident export: %s", non_active_path)
        finally:
            context.close()

    return active_path, non_active_path


def run_phase2(
    run_date: date,
    root: Path,
    *,
    login_mode: bool = False,
    logger: logging.Logger | None = None,
    profile_dir: Path | None = None,
) -> Path:
    if run_date.weekday() != 0:
        raise ValueError("Phase 2 run date must be a Monday; use the most recent Monday or pass --date YYYY-MM-DD")
    log = logger or logging.getLogger(__name__)
    output_dir = root / run_date.isoformat() / "output" / "rdx"
    profile = profile_dir or (PROJECT_DIR / ".auth" / "rdx_chromium_profile")
    active_path, non_active_path = export_rdx_csvs(
        output_dir,
        profile_dir=profile,
        login_mode=login_mode,
        logger=log,
    )
    combined_path = output_dir / COMBINED_EXPORT_TEMPLATE.format(run_date=run_date.isoformat())
    process_rdx_exports(active_path, non_active_path, combined_path, logger=log)
    return combined_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", help="Processing Monday in YYYY-MM-DD format; defaults to the latest due Monday")
    parser.add_argument("--login", action="store_true", help="Open a visible browser and wait for RDX sign-in")
    args = parser.parse_args(argv)
    try:
        run_date = date.fromisoformat(args.date) if args.date else None
    except ValueError:
        parser.error("--date must use YYYY-MM-DD format")

    load_local_env(PROJECT_DIR / ".env")
    root_value = os.environ.get("YARDI_AUTOMATION_ROOT", "").strip()
    if not root_value:
        parser.error("YARDI_AUTOMATION_ROOT is not set in the environment or project .env")
    root = Path(root_value).expanduser()
    timezone_name = os.environ.get("YARDI_TIMEZONE", "America/Toronto")
    login_timeout = int(os.environ.get("YARDI_RDX_LOGIN_TIMEOUT_SECONDS", "900"))
    log_path = root / "logs" / "rdx_phase2.log"
    configure_logging(log_path)
    logger = logging.getLogger("yardi.phase2")
    # The configured IANA zone is used for the date boundary, including when
    # this script is launched by Windows Task Scheduler.
    selected_date = run_date or latest_monday_on_or_before(datetime.now(ZoneInfo(timezone_name)).date())
    logger.info("Phase 2 start: processing date=%s output directory=%s", selected_date, root / selected_date.isoformat() / "output" / "rdx")
    try:
        combined_path = run_phase2(
            selected_date, root, login_mode=args.login, logger=logger,
            profile_dir=Path(os.environ.get("YARDI_RDX_PROFILE_DIR", PROJECT_DIR / ".auth" / "rdx_chromium_profile")),
        )
        logger.info("Phase 2 complete: %s", combined_path)
        return 0
    except Exception:
        logger.exception("Phase 2 failed")
        return 1


if __name__ == "__main__":
    sys.exit(main())
