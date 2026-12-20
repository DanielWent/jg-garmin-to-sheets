import argparse
import io
import json
import os
import re
from datetime import datetime
from typing import Optional

import numpy as np
import pandas as pd
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

PLACEHOLDER_NULLS = ["NA", "N/A", "NaN", "nan", "None", "null", ""]
PACE_RE = re.compile(r"^\s*(\d+):(\d{2}(?:\.\d+)?)\s*$")


def _parse_iso_date_series(series: pd.Series) -> pd.Series:
    s_str = series.astype(str).str.strip().str.split("T").str[0].str.split(" ").str[0]
    parsed = pd.to_datetime(s_str, format="%Y-%m-%d", errors="coerce", utc=True)
    missing_mask = (
        parsed.isna()
        & series.notna()
        & ~series.astype(str).str.strip().str.lower().isin(["nan", "none", "", "null", "nat"])
    )
    if missing_mask.any():
        parsed.loc[missing_mask] = pd.to_datetime(
            series.loc[missing_mask].astype(str).str.strip(),
            dayfirst=True,
            format="mixed",
            errors="coerce",
            utc=True,
        )
    return parsed


def _scale_pace_str(val: object) -> object:
    """Divides 10x-scaled MM:SS paces (minutes >= 10, e.g. 44:46 -> 4:29) by 10."""
    if pd.isna(val):
        return val
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "null", "na", "pending"):
        return val
    m = PACE_RE.match(s)
    if not m:
        return val
    mins = int(m.group(1))
    secs = float(m.group(2))
    if mins < 10:
        return s
    total_sec = mins * 60.0 + secs
    scaled_sec = int(round(total_sec / 10.0))
    p_min, p_sec = divmod(scaled_sec, 60)
    return f"{p_min}:{p_sec:02d}"


def _find_file_id(service, filename: str, folder_id: str) -> Optional[str]:
    safe_filename = filename.replace("'", "\\'")
    query = (
        f"name = '{safe_filename}' and '{folder_id}' in parents and trashed = false"
    )
    results = (
        service.files()
        .list(
            q=query,
            fields="files(id, name)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute(num_retries=5)
    )
    files = results.get("files", [])
    return files[0]["id"] if files else None


def _download_csv(service, file_id: str) -> pd.DataFrame:
    request = service.files().get_media(fileId=file_id)
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    buf.seek(0)
    return pd.read_csv(buf, low_memory=False)


def clean_garmin_dataframe(
    df: pd.DataFrame,
    cutoff_date: str = "2026-06-01",
    clear_pending_before_date: str = "2026-12-20",
) -> tuple:
    """
    Cleans a Garmin summary CSV:
      1. Strips header and string-cell whitespace.
      2. Normalises dates to YYYY-MM-DD and deduplicates (keeping row with most non-null cells).
      3. Fixes 10x-scaled Lactate Threshold Pace (min/km) rows on/after cutoff_date.
      4. Clears stuck 'PENDING' placeholders on dates strictly before clear_pending_before_date.
      5. Sorts descending by Date (YYYY-MM-DD).
    """
    stats = {
        "input_rows": len(df),
        "dropped_unnamed_cols": 0,
        "stripped_headers": 0,
        "duplicates_removed": 0,
        "lt_pace_fixed": 0,
        "pending_cleared": 0,
        "output_rows": 0,
    }

    out = df.copy()
    orig_cols = list(out.columns)
    unnamed = [c for c in orig_cols if str(c).startswith("Unnamed")]
    stats["dropped_unnamed_cols"] = len(unnamed)
    out = out.drop(columns=unnamed, errors="ignore")

    stripped_cols = [str(c).strip() for c in out.columns]
    stats["stripped_headers"] = sum(1 for a, b in zip(out.columns, stripped_cols) if a != b)
    out.columns = stripped_cols

    for col in out.columns:
        if pd.api.types.is_object_dtype(out[col]) or pd.api.types.is_string_dtype(out[col]):
            out[col] = out[col].map(lambda v: v.strip() if isinstance(v, str) else v)

    date_col = "Date (YYYY-MM-DD)" if "Date (YYYY-MM-DD)" in out.columns else out.columns[0]
    parsed_dates = _parse_iso_date_series(out[date_col])
    out = out.loc[parsed_dates.notna()].copy()
    out[date_col] = parsed_dates.loc[parsed_dates.notna()].dt.strftime("%Y-%m-%d")

    out["_non_null_count"] = out.replace(PLACEHOLDER_NULLS + ["PENDING"], np.nan).notna().sum(axis=1)
    before_dedup = len(out)
    out = (
        out.sort_values("_non_null_count", ascending=True)
        .drop_duplicates(subset=[date_col], keep="last")
        .drop(columns=["_non_null_count"])
    )
    stats["duplicates_removed"] = before_dedup - len(out)

    lt_col = "Lactate Threshold Pace (min/km)"
    if lt_col in out.columns:
        mask_lt = out[date_col] >= cutoff_date
        before_lt = out.loc[mask_lt, lt_col].copy()
        after_lt = before_lt.apply(_scale_pace_str)
        stats["lt_pace_fixed"] = int((before_lt.fillna("") != after_lt.fillna("")).sum())
        out.loc[mask_lt, lt_col] = after_lt

    past_mask = out[date_col] < clear_pending_before_date
    if past_mask.any():
        for col in out.columns:
            if col == date_col:
                continue
            col_mask = past_mask & (out[col].astype(str).str.strip().str.upper() == "PENDING")
            cnt = int(col_mask.sum())
            if cnt > 0:
                stats["pending_cleared"] += cnt
                out.loc[col_mask, col] = np.nan

    out = out.sort_values(date_col, ascending=False).reset_index(drop=True)
    stats["output_rows"] = len(out)
    return out, stats


def main():
    parser = argparse.ArgumentParser(description="One-off cleanup for Garmin Drive CSVs.")
    parser.add_argument("--apply", action="store_true", help="Upload cleaned CSVs back to Drive.")
    parser.add_argument("--cutoff-date", default="2026-06-01", help="Earliest date for LT pace 10x fix.")
    parser.add_argument("--clear-pending-before", default="2026-12-20", help="Clear PENDING before this date.")
    args = parser.parse_args()

    creds_json = os.getenv("GOOGLE_SHEETS_CREDENTIALS")
    if not creds_json:
        raise ValueError("GOOGLE_SHEETS_CREDENTIALS environment variable is not set.")

    creds = service_account.Credentials.from_service_account_info(
        json.loads(creds_json), scopes=["https://www.googleapis.com/auth/drive"]
    )
    service = build("drive", "v3", credentials=creds)

    targets = [
        ("USER1", os.getenv("DRIVE_FOLDER_ID") or os.getenv("USER1_DRIVE_FOLDER_ID"), "drw_garmin_data.csv"),
        ("USER2", os.getenv("USER2_DRIVE_FOLDER_ID"), "aflw_garmin_data.csv"),
    ]

    for label, folder_id, filename in targets:
        if not folder_id:
            print(f"[{label}] Skipping {filename}: folder ID env var not set.")
            continue

        file_id = _find_file_id(service, filename, folder_id)
        if not file_id:
            print(f"[{label}] Skipping {filename}: not found in folder.")
            continue

        raw_df = _download_csv(service, file_id)
        backup_name = f"backup_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}_{filename}"
        raw_df.to_csv(backup_name, index=False)

        cleaned_df, stats = clean_garmin_dataframe(
            raw_df,
            cutoff_date=args.cutoff_date,
            clear_pending_before_date=args.clear_pending_before,
        )
        print(f"[{label}] {filename}: {stats} (local backup: {backup_name})")

        if args.apply:
            cleaned_path = f"cleaned_{filename}"
            cleaned_df.to_csv(cleaned_path, index=False)
            media = MediaFileUpload(cleaned_path, mimetype="text/csv", resumable=True)
            service.files().update(
                fileId=file_id, media_body=media, fields="id, modifiedTime"
            ).execute(num_retries=5)
            print(f"[{label}] Uploaded cleaned {filename} to Drive.")


if __name__ == "__main__":
    main()
