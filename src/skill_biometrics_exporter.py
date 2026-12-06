import io
import json
import os
import re
import sys
import tempfile
from typing import Dict, List, Optional

import numpy as np
import pandas as pd
from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
RECENT_DAILY_WINDOW_DAYS = 60

USERS = [
    {
        "label": "Daniel",
        "prefix": "drw_",
        "source_folder_id": os.getenv(
            "DRW_SOURCE_FOLDER_ID", "1I6FkzRilTBm0zYHTzOqRwuzbJlsPxEo1"
        ),
        "output_folder_id": os.getenv(
            "DRW_OUTPUT_FOLDER_ID", "1rcyfE_q64FVBQce_FDmAseuayfDs_RzL"
        ),
        "garmin_filename": "drw_garmin_data.csv",
        "withings_filename": "drw_withings_bodyscan_data.csv",
        "baseline_bp_rows": [
            {
                "Date (YYYY-MM-DD)": "1993-01-04",
                "Systolic Blood Pressure (mmHg)": 115,
                "Diastolic Blood Pressure (mmHg)": 70,
                "Source": "King George Hospital Paediatrics",
                "Context": "Paediatric UTI review",
            }
        ],
    },
    {
        "label": "April",
        "prefix": "aflw_",
        "source_folder_id": os.getenv(
            "AFLW_SOURCE_FOLDER_ID", "1OANAnD07A2mDXLckIYZZvqlG4aWrA39H"
        ),
        "output_folder_id": os.getenv(
            "AFLW_OUTPUT_FOLDER_ID", "1qOmgohljP-vLVzsyPNver0Ky6neQg0vW"
        ),
        "garmin_filename": "aflw_garmin_data.csv",
        "withings_filename": "aflw_withings_bodyscan_data.csv",
        # Add any non-Garmin clinic BP readings here using the same format as Daniel's above.
        "baseline_bp_rows": [],
    },
]

INTERNAL_BIOMETRICS_COLS = [
    "date",
    "weight_kg",
    "body_fat_pct",
    "visceral_fat",
    "pwv_ms",
    "vascular_age_yr",
    "nerve_health",
    "afib_status",
    "non_sinus_days",
    "rhr_bpm",
    "hrv_ms",
    "hrv_status",
    "readiness",
    "sleep_start",
    "sleep_end",
    "sleep_min",
    "deep_min",
    "rem_min",
    "awake_min",
    "sleep_score",
    "spo2_pct",
    "resp_brpm",
    "stress_avg",
    "bb_min",
    "bb_max",
    "steps",
    "active_kcal",
    "vo2max",
    "run_km",
]

DAILY_BIOMETRICS_COLUMNS = [
    "Date (YYYY-MM-DD)",
    "Daily Weight (kg)",
    "Daily Body Fat (%)",
    "Daily Visceral Fat Rating",
    "Daily Pulse Wave Velocity (m/s)",
    "Daily Vascular Age (years)",
    "Daily Nerve Health Score",
    "Daily ECG Rhythm Status",
    "Daily Non-Sinus ECG Days (0-1)",
    "Daily Overnight Resting Heart Rate (bpm)",
    "Daily Overnight HRV RMSSD (ms)",
    "Daily Garmin HRV Status",
    "Daily Morning Training Readiness (0-100)",
    "Daily Sleep Start Time (HH:MM)",
    "Daily Sleep End Time (HH:MM)",
    "Daily Total Sleep Duration (min)",
    "Daily Deep Sleep Duration (min)",
    "Daily REM Sleep Duration (min)",
    "Daily Awake Time During Sleep (min)",
    "Daily Garmin Sleep Score (0-100)",
    "Daily Overnight Average SpO2 (%)",
    "Daily Overnight Respiration Rate (breaths/min)",
    "Daily Average Stress Score (0-100)",
    "Daily Min Body Battery (0-100)",
    "Daily Max Body Battery (0-100)",
    "Daily Steps (count)",
    "Daily Active Calories (kcal)",
    "Daily VO2 Max (ml/kg/min)",
    "Daily Running Distance (km)",
]

WEEKLY_BIOMETRICS_COLUMNS = [
    "Week Start Date (Monday YYYY-MM-DD)",
    "Weekly Mean Weight (kg)",
    "Weekly Mean Body Fat (%)",
    "Weekly Mean Visceral Fat Rating",
    "Weekly Mean Pulse Wave Velocity (m/s)",
    "Weekly Mean Vascular Age (years)",
    "Weekly Mean Nerve Health Score",
    "Weekly ECG Rhythm Summary",
    "Weekly Non-Sinus ECG Days (count)",
    "Weekly Mean Overnight Resting Heart Rate (bpm)",
    "Weekly Mean Overnight HRV RMSSD (ms)",
    "Weekly End-of-Week Garmin HRV Status",
    "Weekly Mean Morning Training Readiness (0-100)",
    "Weekly Mean Sleep Start Time (HH:MM)",
    "Weekly Mean Sleep End Time (HH:MM)",
    "Weekly Mean Total Sleep Duration (min)",
    "Weekly Mean Deep Sleep Duration (min)",
    "Weekly Mean REM Sleep Duration (min)",
    "Weekly Mean Awake Time During Sleep (min)",
    "Weekly Mean Garmin Sleep Score (0-100)",
    "Weekly Mean Overnight SpO2 (%)",
    "Weekly Mean Overnight Respiration Rate (breaths/min)",
    "Weekly Mean Stress Score (0-100)",
    "Weekly Mean Min Body Battery (0-100)",
    "Weekly Mean Max Body Battery (0-100)",
    "Weekly Mean Daily Steps (count)",
    "Weekly Mean Daily Active Calories (kcal)",
    "Weekly End-of-Week VO2 Max (ml/kg/min)",
    "Weekly Total Running Distance (km)",
]

AFIB_STATUS_MAP = {
    "sinus rhythm (no signs of afib)": "Sinus Rhythm",
    "high heart rate (no signs of afib)": "High Heart Rate (No AFib)",
    "low heart rate (no signs of afib)": "Low Heart Rate (No AFib)",
    "poor recording": "Poor Recording",
    "inconclusive": "Inconclusive",
    "signs of afib": "Possible AFib",
    "atrial fibrillation": "Possible AFib",
}


# ---------------------------------------------------------------------------
# Parsing & Cleaning Helpers
# ---------------------------------------------------------------------------
def parse_to_iso_date(series: pd.Series) -> pd.Series:
    """Parse mixed date/timestamp strings cleanly to YYYY-MM-DD."""
    s_str = (
        series.astype(str)
        .str.strip()
        .str.split("T")
        .str[0]
        .str.split(" ")
        .str[0]
    )
    s_dt = pd.to_datetime(s_str, format="%Y-%m-%d", errors="coerce")
    missing = (
        s_dt.isna()
        & series.notna()
        & ~series.astype(str).str.strip().str.lower().isin(
            ["nan", "none", "", "null", "pending"]
        )
    )
    if missing.any():
        s_dt.loc[missing] = pd.to_datetime(
            series.loc[missing], dayfirst=True, format="mixed", errors="coerce"
        )
    return s_dt.dt.strftime("%Y-%m-%d")


def clean_pending(df: pd.DataFrame) -> pd.DataFrame:
    """Replace 'PENDING' placeholders and blank strings with NaN."""
    df = df.copy()
    for col in df.select_dtypes(include=["object", "string"]).columns:
        cleaned = df[col].astype(str).str.strip()
        mask = cleaned.str.lower().isin(["pending", "nan", "none", "null", ""])
        df.loc[mask, col] = np.nan
    return df


def find_col(
    df: pd.DataFrame, candidates: List[str], fallback_idx: Optional[int] = None
) -> Optional[str]:
    """Return the first matching column name (case-insensitive), or fallback index."""
    lower_map = {c.strip().lower(): c for c in df.columns}
    for cand in candidates:
        match = lower_map.get(cand.strip().lower())
        if match is not None:
            return match
    if fallback_idx is not None and 0 <= fallback_idx < len(df.columns):
        return df.columns[fallback_idx]
    return None


def get_numeric_series(
    df: pd.DataFrame, candidates: List[str], fallback_idx: Optional[int] = None
) -> pd.Series:
    col = find_col(df, candidates, fallback_idx=fallback_idx)
    if col is None:
        return pd.Series(np.nan, index=df.index, dtype="float64")
    return pd.to_numeric(df[col], errors="coerce")


def get_text_series(
    df: pd.DataFrame, candidates: List[str], fallback_idx: Optional[int] = None
) -> pd.Series:
    col = find_col(df, candidates, fallback_idx=fallback_idx)
    if col is None:
        return pd.Series(np.nan, index=df.index, dtype="object")
    s = df[col].astype(str).str.strip()
    return s.mask(s.str.lower().isin(["nan", "none", "null", "pending", ""]))


def normalise_pace(val) -> Optional[str]:
    """Normalise pace strings like '04:18', '4:30', or decimal min/km to 'M:SS'."""
    if pd.isna(val):
        return np.nan
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "null", "pending"):
        return np.nan
    if ":" in s:
        parts = s.split(":")
        try:
            mins = int(float(parts[0]))
            secs = int(round(float(parts[1])))
            if secs == 60:
                mins += 1
                secs = 0
            return f"{mins}:{secs:02d}"
        except (ValueError, IndexError):
            return s
    try:
        total_sec = int(round(float(s) * 60.0))
        mins, secs = divmod(total_sec, 60)
        return f"{mins}:{secs:02d}"
    except ValueError:
        return s


def normalise_afib_status(val) -> Optional[str]:
    """Standardise Withings ECG/AFib status labels into concise readable text."""
    if pd.isna(val):
        return np.nan
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "null", "pending"):
        return np.nan
    mapped = AFIB_STATUS_MAP.get(s.lower())
    return mapped if mapped else s


def clean_training_status(val) -> Optional[str]:
    """Strip Garmin's trailing numeric sub-code (e.g. 'MAINTAINING_2' -> 'MAINTAINING')."""
    if pd.isna(val):
        return np.nan
    s = str(val).strip()
    if not s or s.lower() in ("nan", "none", "null", "pending"):
        return np.nan
    return re.sub(r"_\d+$", "", s)


def last_non_null(series: pd.Series):
    valid = series.dropna()
    return valid.iloc[-1] if not valid.empty else np.nan


def summarise_weekly_ecg_status(series: pd.Series):
    """Return 'Sinus Rhythm' if all weekly scans were sinus, else distinct non-sinus labels."""
    valid = series.dropna()
    if valid.empty:
        return np.nan
    non_sinus = [v for v in valid if v != "Sinus Rhythm"]
    if not non_sinus:
        return "Sinus Rhythm"
    unique_non_sinus = list(dict.fromkeys(non_sinus))
    return "; ".join(unique_non_sinus)


def mean_clock_time(series: pd.Series, pivot_hour: int = 12):
    """Compute circular mean of 'HH:MM' strings, handling overnight midnight wrap-around."""
    minutes_list = []
    for val in series.dropna():
        s = str(val).strip()
        if ":" not in s:
            continue
        parts = s.split(":")
        try:
            hours = int(float(parts[0]))
            mins = int(float(parts[1]))
            total_mins = hours * 60 + mins
            if hours < pivot_hour:
                total_mins += 24 * 60
            minutes_list.append(total_mins)
        except (ValueError, IndexError):
            continue

    if not minutes_list:
        return np.nan
    avg_mins = int(round(float(np.mean(minutes_list)))) % (24 * 60)
    hours, mins = divmod(avg_mins, 60)
    return f"{hours:02d}:{mins:02d}"


def round_columns(
    df: pd.DataFrame, int_cols: List[str], dp1_cols: List[str], dp2_cols: List[str]
) -> pd.DataFrame:
    df = df.copy()
    for col in int_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").round().astype("Int64")
    for col in dp1_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").round(1)
    for col in dp2_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").round(2)
    return df


def format_biometrics_table(df: pd.DataFrame, target_columns: List[str]) -> pd.DataFrame:
    """Apply uniform rounding and map internal columns 1-to-1 to target headers."""
    df = round_columns(
        df,
        int_cols=[
            "non_sinus_days",
            "sleep_min",
            "deep_min",
            "rem_min",
            "awake_min",
            "steps",
            "active_kcal",
        ],
        dp1_cols=[
            "body_fat_pct",
            "visceral_fat",
            "vascular_age_yr",
            "nerve_health",
            "rhr_bpm",
            "hrv_ms",
            "readiness",
            "spo2_pct",
            "resp_brpm",
            "sleep_score",
            "stress_avg",
            "bb_min",
            "bb_max",
            "vo2max",
        ],
        dp2_cols=["weight_kg", "pwv_ms", "run_km"],
    )

    for col in INTERNAL_BIOMETRICS_COLS:
        if col not in df.columns:
            df[col] = np.nan

    rename_map = dict(zip(INTERNAL_BIOMETRICS_COLS, target_columns))
    df = df[INTERNAL_BIOMETRICS_COLS].rename(columns=rename_map)
    return df[target_columns]


# ---------------------------------------------------------------------------
# Core Data Preparation
# ---------------------------------------------------------------------------
def prepare_garmin_daily(df_garmin_raw: pd.DataFrame) -> pd.DataFrame:
    """Clean and standardise raw Garmin daily CSV into canonical internal columns."""
    if df_garmin_raw is None or df_garmin_raw.empty:
        return pd.DataFrame(columns=["date"])

    raw = clean_pending(df_garmin_raw)
    date_col = find_col(raw, ["Date (YYYY-MM-DD)", "Date"], fallback_idx=0)
    out = pd.DataFrame(index=raw.index)
    out["date"] = parse_to_iso_date(raw[date_col])

    # Numeric Garmin columns
    out["rhr_bpm"] = get_numeric_series(
        raw, ["Overnight Resting HR (bpm)", "Overnight Resting HR (raw bpm)"]
    )
    out["hrv_ms"] = get_numeric_series(
        raw, ["Overnight HRV (ms)", "Average Overnight RMSSD HRV (ms)"], fallback_idx=34
    )
    out["spo2_pct"] = get_numeric_series(raw, ["Overnight Average Pulse Ox / SpO2 (%)"])
    out["resp_brpm"] = get_numeric_series(
        raw,
        ["Overnight Respiration Rate (brpm)", "Overnight Respiration Rate (breaths/min)"],
    )
    out["sleep_min"] = get_numeric_series(raw, ["Sleep Length (min)"])
    out["deep_min"] = get_numeric_series(raw, ["Deep Sleep (min)"])
    out["rem_min"] = get_numeric_series(raw, ["REM Sleep (min)"])
    out["awake_min"] = get_numeric_series(raw, ["Awake Time (min)"])
    out["sleep_score"] = get_numeric_series(raw, ["Garmin Sleep Score (0-100)"])
    out["readiness"] = get_numeric_series(
        raw, ["Morning Garmin Training Readiness (0-100)"]
    )
    out["stress_avg"] = get_numeric_series(raw, ["Garmin Average Stress Score (0-100)"])
    out["bb_min"] = get_numeric_series(raw, ["Daily Min Body Battery (0-100)"])
    out["bb_max"] = get_numeric_series(
        raw,
        ["Daily Max Body Battery (0-100)", "Daily Max Body Battery (0 - 100)"],
        fallback_idx=21,
    )
    out["steps"] = get_numeric_series(raw, ["Daily Steps", "Daily Steps (count)"])
    out["active_kcal"] = get_numeric_series(raw, ["Daily Active Calories"])
    out["vo2max"] = get_numeric_series(raw, ["VO2 Max (ml/kg/min)"])
    out["runs"] = get_numeric_series(raw, ["Total Running Activities Count"])
    out["run_km"] = get_numeric_series(raw, ["Total Running Distance (km)"])
    out["run_dur_min"] = get_numeric_series(raw, ["Total Running Duration (min)"])
    out["lt_hr_bpm"] = get_numeric_series(raw, ["Lactate Threshold Heart Rate (bpm)"])
    out["lt_power_w"] = get_numeric_series(
        raw,
        ["Lactate Threshold Power (W)", "Lactate Threshold Power (Watts)"],
    )
    out["load_7d"] = get_numeric_series(raw, ["Garmin Training Load (7 Day Sum)"])
    out["systolic_mmhg"] = get_numeric_series(raw, ["Systolic Blood Pressure (mmHg)"])
    out["diastolic_mmhg"] = get_numeric_series(raw, ["Diastolic Blood Pressure (mmHg)"])

    # Text Garmin columns
    out["hrv_status"] = get_text_series(raw, ["Garmin HRV Status (Text Label)"])
    out["sleep_start"] = get_text_series(raw, ["Sleep Start Time"])
    out["sleep_end"] = get_text_series(raw, ["Sleep End Time"])
    out["pace_min_km"] = get_text_series(
        raw, ["Average Pace for that day's runs"]
    ).apply(normalise_pace)
    out["gap_min_km"] = get_text_series(
        raw,
        [
            "Average Grade Adjusted Pace for that day's runs (weighted by distance or time)",
            "Average Grade Adjusted Pace (min/km)",
        ],
    ).apply(normalise_pace)
    out["lt_pace"] = get_text_series(
        raw, ["Lactate Threshold Pace (min/km)"]
    ).apply(normalise_pace)
    out["training_status"] = get_text_series(
        raw, ["Garmin Training Status (Text Label)"]
    ).apply(clean_training_status)

    out = out.dropna(subset=["date"])
    out = (
        out.sort_values("date")
        .drop_duplicates(subset=["date"], keep="last")
        .reset_index(drop=True)
    )
    return out


def prepare_withings_daily(df_withings_raw: pd.DataFrame) -> pd.DataFrame:
    """Clean, deduplicate, and standardise raw Withings BodyScan CSV to 1 row per date."""
    cols = [
        "date",
        "weight_kg",
        "body_fat_pct",
        "visceral_fat",
        "pwv_ms",
        "vascular_age_yr",
        "nerve_health",
        "afib_status",
    ]
    if df_withings_raw is None or df_withings_raw.empty:
        return pd.DataFrame(columns=cols)

    raw = clean_pending(df_withings_raw)
    date_col = find_col(raw, ["date", "Date", "Date (YYYY-MM-DD)"], fallback_idx=0)

    tmp = pd.DataFrame(index=raw.index)
    tmp["_ts"] = pd.to_datetime(raw[date_col], format="mixed", errors="coerce")
    tmp["date"] = parse_to_iso_date(raw[date_col])
    tmp["weight_kg"] = get_numeric_series(raw, ["Weight (kg)"], fallback_idx=1)
    tmp["body_fat_pct"] = get_numeric_series(raw, ["Body Fat (%)"])
    tmp["visceral_fat"] = get_numeric_series(raw, ["Visceral Fat Rating"])
    tmp["pwv_ms"] = get_numeric_series(raw, ["Pulse Wave Velocity (m/s)"])
    tmp["vascular_age_yr"] = get_numeric_series(raw, ["Vascular Age (years)"])
    tmp["nerve_health"] = get_numeric_series(raw, ["Nerve Health Score"])
    tmp["afib_status"] = get_text_series(raw, ["AFib Status"]).apply(
        normalise_afib_status
    )

    tmp = tmp.dropna(subset=["date"]).sort_values(["date", "_ts"], na_position="first")

    grouped = (
        tmp.groupby("date", as_index=False)
        .agg(
            {
                "weight_kg": "mean",
                "body_fat_pct": "mean",
                "visceral_fat": "mean",
                "pwv_ms": "mean",
                "vascular_age_yr": "mean",
                "nerve_health": "mean",
                "afib_status": last_non_null,
            }
        )
        .sort_values("date")
        .reset_index(drop=True)
    )
    return grouped[cols]


# ---------------------------------------------------------------------------
# Builders for Files A, B, C, and D (Sorted newest-first with explicit headers)
# ---------------------------------------------------------------------------
def build_biometrics_weekly_summary(df_daily: pd.DataFrame) -> pd.DataFrame:
    """File A: Multi-year ISO-week (Monday-start) physiological & body composition summary."""
    if df_daily.empty:
        return pd.DataFrame(columns=WEEKLY_BIOMETRICS_COLUMNS)

    df = df_daily.copy()
    dt = pd.to_datetime(df["date"])
    df["date"] = (dt - pd.to_timedelta(dt.dt.weekday, unit="D")).dt.strftime(
        "%Y-%m-%d"
    )
    df = df.sort_values("date")

    has_ecg = df["afib_status"].notna()
    df["_non_sinus"] = np.where(
        has_ecg, (df["afib_status"] != "Sinus Rhythm").astype(float), np.nan
    )

    weekly = (
        df.groupby("date", as_index=False)
        .agg(
            weight_kg=("weight_kg", "mean"),
            body_fat_pct=("body_fat_pct", "mean"),
            visceral_fat=("visceral_fat", "mean"),
            pwv_ms=("pwv_ms", "mean"),
            vascular_age_yr=("vascular_age_yr", "mean"),
            nerve_health=("nerve_health", "mean"),
            afib_status=("afib_status", summarise_weekly_ecg_status),
            non_sinus_days=("_non_sinus", lambda s: s.sum(min_count=1)),
            rhr_bpm=("rhr_bpm", "mean"),
            hrv_ms=("hrv_ms", "mean"),
            hrv_status=("hrv_status", last_non_null),
            readiness=("readiness", "mean"),
            sleep_start=("sleep_start", lambda s: mean_clock_time(s, pivot_hour=12)),
            sleep_end=("sleep_end", lambda s: mean_clock_time(s, pivot_hour=4)),
            sleep_min=("sleep_min", "mean"),
            deep_min=("deep_min", "mean"),
            rem_min=("rem_min", "mean"),
            awake_min=("awake_min", "mean"),
            sleep_score=("sleep_score", "mean"),
            spo2_pct=("spo2_pct", "mean"),
            resp_brpm=("resp_brpm", "mean"),
            stress_avg=("stress_avg", "mean"),
            bb_min=("bb_min", "mean"),
            bb_max=("bb_max", "mean"),
            steps=("steps", "mean"),
            active_kcal=("active_kcal", "mean"),
            vo2max=("vo2max", last_non_null),
            run_km=("run_km", lambda s: s.sum(min_count=1)),
        )
        .sort_values("date", ascending=False)
        .reset_index(drop=True)
    )

    return format_biometrics_table(weekly, WEEKLY_BIOMETRICS_COLUMNS)


def build_biometrics_daily_recent(
    df_daily: pd.DataFrame, window_days: int = RECENT_DAILY_WINDOW_DAYS
) -> pd.DataFrame:
    """File B: Rolling recent daily Garmin + Withings readings (default last 60 calendar days)."""
    if df_daily.empty:
        return pd.DataFrame(columns=DAILY_BIOMETRICS_COLUMNS)

    df = df_daily.copy()
    dt = pd.to_datetime(df["date"])
    cutoff = dt.max() - pd.Timedelta(days=window_days - 1)
    recent = (
        df[dt >= cutoff]
        .sort_values("date", ascending=False)
        .reset_index(drop=True)
    )

    has_ecg = recent["afib_status"].notna()
    recent["non_sinus_days"] = np.where(
        has_ecg, (recent["afib_status"] != "Sinus Rhythm").astype(float), np.nan
    )

    return format_biometrics_table(recent, DAILY_BIOMETRICS_COLUMNS)


def build_running_training_log(df_garmin: pd.DataFrame) -> pd.DataFrame:
    """File C: Running-days (and lactate threshold update days) telemetry."""
    target_cols = [
        "Date (YYYY-MM-DD)",
        "Running Activities (count)",
        "Running Distance (km)",
        "Running Duration (min)",
        "Average Running Pace (min/km)",
        "Grade Adjusted Pace (min/km)",
        "VO2 Max (ml/kg/min)",
        "Lactate Threshold Pace (min/km)",
        "Lactate Threshold Heart Rate (bpm)",
        "Lactate Threshold Power (W)",
        "Garmin 7-Day Training Load",
        "Garmin Training Status",
    ]
    if df_garmin.empty:
        return pd.DataFrame(columns=target_cols)

    # df_garmin is sorted ascending by date; only treat LT power as a standalone
    # trigger when its value changes so repeated standing values do not pull in rest days.
    lt_power_changed = df_garmin["lt_power_w"].notna() & (
        df_garmin["lt_power_w"] != df_garmin["lt_power_w"].shift(1)
    )

    mask = (
        (df_garmin["runs"].fillna(0) > 0)
        | (df_garmin["run_km"].fillna(0) > 0)
        | df_garmin["lt_pace"].notna()
        | df_garmin["lt_hr_bpm"].notna()
        | lt_power_changed
    )
    runs_df = (
        df_garmin.loc[mask]
        .copy()
        .sort_values("date", ascending=False)
        .reset_index(drop=True)
    )
    if runs_df.empty:
        return pd.DataFrame(columns=target_cols)

    runs_df = round_columns(
        runs_df,
        int_cols=["runs", "lt_hr_bpm", "lt_power_w", "load_7d"],
        dp1_cols=["run_dur_min", "vo2max"],
        dp2_cols=["run_km"],
    )

    rename_map = {
        "date": "Date (YYYY-MM-DD)",
        "runs": "Running Activities (count)",
        "run_km": "Running Distance (km)",
        "run_dur_min": "Running Duration (min)",
        "pace_min_km": "Average Running Pace (min/km)",
        "gap_min_km": "Grade Adjusted Pace (min/km)",
        "vo2max": "VO2 Max (ml/kg/min)",
        "lt_pace": "Lactate Threshold Pace (min/km)",
        "lt_hr_bpm": "Lactate Threshold Heart Rate (bpm)",
        "lt_power_w": "Lactate Threshold Power (W)",
        "load_7d": "Garmin 7-Day Training Load",
        "training_status": "Garmin Training Status",
    }
    runs_df = runs_df.rename(columns=rename_map)
    return runs_df[target_cols]


def build_blood_pressure_log(
    df_garmin: pd.DataFrame, baseline_rows: Optional[List[Dict]] = None
) -> pd.DataFrame:
    """File D: Discrete blood pressure log combining Garmin BP rows and optional clinic baselines."""
    target_cols = [
        "Date (YYYY-MM-DD)",
        "Systolic Blood Pressure (mmHg)",
        "Diastolic Blood Pressure (mmHg)",
        "Source",
        "Context",
    ]
    frames = []

    if baseline_rows:
        frames.append(pd.DataFrame(baseline_rows))

    if not df_garmin.empty and {"systolic_mmhg", "diastolic_mmhg"}.issubset(
        df_garmin.columns
    ):
        bp_g = df_garmin[
            df_garmin["systolic_mmhg"].notna() & df_garmin["diastolic_mmhg"].notna()
        ][["date", "systolic_mmhg", "diastolic_mmhg"]].copy()
        if not bp_g.empty:
            bp_g = bp_g.rename(
                columns={
                    "date": "Date (YYYY-MM-DD)",
                    "systolic_mmhg": "Systolic Blood Pressure (mmHg)",
                    "diastolic_mmhg": "Diastolic Blood Pressure (mmHg)",
                }
            )
            bp_g["Source"] = "Garmin"
            bp_g["Context"] = ""
            frames.append(bp_g)

    if not frames:
        return pd.DataFrame(columns=target_cols)

    combined = pd.concat(frames, ignore_index=True)
    combined = round_columns(
        combined,
        int_cols=[
            "Systolic Blood Pressure (mmHg)",
            "Diastolic Blood Pressure (mmHg)",
        ],
        dp1_cols=[],
        dp2_cols=[],
    )
    combined = (
        combined.sort_values("Date (YYYY-MM-DD)", ascending=False)
        .drop_duplicates(
            subset=[
                "Date (YYYY-MM-DD)",
                "Systolic Blood Pressure (mmHg)",
                "Diastolic Blood Pressure (mmHg)",
            ],
            keep="first",
        )
        .reset_index(drop=True)
    )
    return combined[target_cols]


def generate_user_skill_csvs(
    df_garmin_raw: pd.DataFrame,
    df_withings_raw: pd.DataFrame,
    prefix: str,
    output_dir: str,
    baseline_bp_rows: Optional[List[Dict]] = None,
) -> Dict[str, str]:
    """Build and write Files A, B, C, and D for a single user. Returns {filename: local_path}."""
    df_garmin = prepare_garmin_daily(df_garmin_raw)
    df_withings = prepare_withings_daily(df_withings_raw)
    df_daily = (
        pd.merge(df_garmin, df_withings, on="date", how="outer")
        .sort_values("date")
        .reset_index(drop=True)
    )

    outputs = {
        f"{prefix}biometrics_weekly_summary.csv": build_biometrics_weekly_summary(df_daily),
        f"{prefix}biometrics_daily_recent.csv": build_biometrics_daily_recent(df_daily),
        f"{prefix}running_training_log.csv": build_running_training_log(df_garmin),
        f"{prefix}blood_pressure_log.csv": build_blood_pressure_log(
            df_garmin, baseline_bp_rows
        ),
    }

    written = {}
    for filename, df_out in outputs.items():
        local_path = os.path.join(output_dir, filename)
        df_out.to_csv(local_path, index=False, na_rep="")
        written[filename] = local_path
        print(
            f"  Generated {filename}: {len(df_out)} rows x {len(df_out.columns)} cols "
            f"({os.path.getsize(local_path):,} bytes)"
        )
    return written


# ---------------------------------------------------------------------------
# Google Drive Helpers
# ---------------------------------------------------------------------------
def get_file_id(service, filename: str, folder_id: str) -> Optional[str]:
    safe_filename = filename.replace("'", "\\'")
    query = f"name='{safe_filename}' and '{folder_id}' in parents and trashed=false"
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
    items = results.get("files", [])
    return items[0]["id"] if items else None


def download_drive_csv(service, file_id: str) -> pd.DataFrame:
    request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
    buf = io.BytesIO()
    downloader = MediaIoBaseDownload(buf, request)
    done = False
    while not done:
        _, done = downloader.next_chunk()
    buf.seek(0)
    return pd.read_csv(buf)


def upload_csv_to_drive(
    service, local_path: str, filename: str, folder_id: str
) -> str:
    existing_id = get_file_id(service, filename, folder_id)
    media = MediaFileUpload(local_path, mimetype="text/csv", resumable=True)

    if existing_id:
        service.files().update(
            fileId=existing_id,
            media_body=media,
            fields="id, modifiedTime",
            supportsAllDrives=True,
        ).execute(num_retries=5)
        return "updated"

    file_metadata = {
        "name": filename,
        "parents": [folder_id],
        "mimeType": "text/csv",
    }
    try:
        service.files().create(
            body=file_metadata,
            media_body=media,
            fields="id, modifiedTime",
            supportsAllDrives=True,
        ).execute(num_retries=5)
        return "created"
    except HttpError as exc:
        if "storageQuotaExceeded" in str(exc):
            raise RuntimeError(
                f"Google Drive blocked creating new file '{filename}' because service accounts "
                f"have 0 GB quota in personal My Drive folders. Create an empty placeholder file "
                f"named '{filename}' inside the destination folder once manually, and future runs "
                f"will update it in place."
            ) from exc
        raise


def process_user(drive_service, user_cfg: Dict) -> None:
    label = user_cfg["label"]
    source_folder_id = user_cfg["source_folder_id"]
    output_folder_id = user_cfg["output_folder_id"]

    if not source_folder_id:
        raise ValueError(f"Source folder ID is not configured for {label}.")
    if not output_folder_id:
        raise ValueError(f"Output folder ID is not configured for {label}.")

    print(f"\n=== Processing {label} ({user_cfg['prefix']}*) ===")
    garmin_id = get_file_id(drive_service, user_cfg["garmin_filename"], source_folder_id)
    withings_id = get_file_id(
        drive_service, user_cfg["withings_filename"], source_folder_id
    )

    if not garmin_id:
        raise FileNotFoundError(
            f"Could not find '{user_cfg['garmin_filename']}' in Drive source folder."
        )
    if not withings_id:
        raise FileNotFoundError(
            f"Could not find '{user_cfg['withings_filename']}' in Drive source folder."
        )

    print("Downloading raw Garmin and Withings CSVs...")
    df_garmin_raw = download_drive_csv(drive_service, garmin_id)
    df_withings_raw = download_drive_csv(drive_service, withings_id)

    with tempfile.TemporaryDirectory() as tmp_dir:
        written = generate_user_skill_csvs(
            df_garmin_raw=df_garmin_raw,
            df_withings_raw=df_withings_raw,
            prefix=user_cfg["prefix"],
            output_dir=tmp_dir,
            baseline_bp_rows=user_cfg.get("baseline_bp_rows"),
        )
        for filename, local_path in written.items():
            action = upload_csv_to_drive(
                drive_service, local_path, filename, output_folder_id
            )
            print(f"  Drive {action}: {filename}")


def main() -> None:
    service_account_json = os.getenv("GOOGLE_SHEETS_CREDENTIALS")
    if not service_account_json:
        raise ValueError("GOOGLE_SHEETS_CREDENTIALS environment variable is not set.")

    print("Authenticating with Google Drive...")
    creds = service_account.Credentials.from_service_account_info(
        json.loads(service_account_json),
        scopes=["https://www.googleapis.com/auth/drive"],
    )
    drive_service = build("drive", "v3", credentials=creds)

    errors = []
    for user_cfg in USERS:
        try:
            process_user(drive_service, user_cfg)
        except Exception as exc:
            print(f"ERROR processing {user_cfg['label']}: {exc}", file=sys.stderr)
            errors.append((user_cfg["label"], exc))

    if errors:
        failed_users = ", ".join(label for label, _ in errors)
        raise SystemExit(f"Export failed for: {failed_users}")

    print("\nAll skill biometrics exports completed successfully.")


if __name__ == "__main__":
    main()
