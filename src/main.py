import asyncio
import json
import logging
import os
import random
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd
import typer
from dotenv import find_dotenv, load_dotenv

from src.config import (
    ACTIVITY_HEADERS,
    GENERAL_SUMMARY_HEADERS,
    HEADER_TO_ATTRIBUTE_MAP,
    GarminMetrics,
)
from src.drive_client import GoogleDriveClient
from src.garmin_client import GarminClient

logging.getLogger("hpack").setLevel(logging.WARNING)

log_level_str = os.getenv("LOG_LEVEL", "INFO").upper()
log_level = getattr(logging, log_level_str, logging.INFO)
logging.basicConfig(level=log_level, format="%(asctime)s - %(levelname)s - %(message)s")
logger = logging.getLogger(__name__)

app = typer.Typer()

# Allows overriding timezone via environment variable, defaulting to London (GMT/BST)
TARGET_TIMEZONE = ZoneInfo(os.getenv("TIMEZONE", "Europe/London"))

# Intraday fields that continue changing until evening; marked PENDING before 18:00 local time
INTRADAY_PENDING_FIELDS = [
    "average_stress",
    "average_waking_stress",
    "steps",
    "floors_climbed",
    "total_calories",
    "intensity_minutes",
    "body_battery_min",
    "body_battery_charged",
    "body_battery_drained",
    "moderate_intensity_minutes",
    "vigorous_intensity_minutes",
    "active_calories",
    "rest_stress_duration",
    "low_stress_duration",
    "medium_stress_duration",
    "high_stress_duration",
]

# Daily activity totals that should not be stamped as 0.0 during an incomplete morning
INTRADAY_ACTIVITY_TOTAL_FIELDS = [
    "total_walking_distance",
    "total_walking_duration",
    "total_running_count",
    "total_running_distance",
    "total_running_duration",
    "total_strength_duration",
]


def get_local_time() -> datetime:
    """Safely retrieves the current datetime in local time (handles GMT/BST automatically)."""
    return datetime.now(TARGET_TIMEZONE)


def get_local_date() -> date:
    """Safely retrieves the current date in local time."""
    return get_local_time().date()


def ensure_credentials_file_exists():
    creds_path = Path("credentials/client_secret.json")
    if creds_path.exists():
        return

    logger.info("client_secret.json not found. Attempting to create from environment variable...")
    raw_json = os.environ.get("GOOGLE_SHEETS_CREDENTIALS")

    if not raw_json:
        logger.error(
            "CRITICAL: 'credentials/client_secret.json' is missing and 'GOOGLE_SHEETS_CREDENTIALS' env var is empty."
        )
        sys.exit(1)

    try:
        creds_path.parent.mkdir(parents=True, exist_ok=True)
        json_content = json.loads(raw_json)
        with open(creds_path, "w") as f:
            json.dump(json_content, f, indent=2)
        logger.info(f"Successfully created {creds_path} from environment secret.")
    except Exception as e:
        logger.error(f"Failed to write credentials file: {e}")
        sys.exit(1)


def calculate_age(dob_str: Optional[str], target_date: date) -> Optional[float]:
    if not dob_str:
        return None
    try:
        dob = datetime.strptime(dob_str, "%Y-%m-%d").date()
        delta = target_date - dob
        return round(delta.days / 365.25, 1)
    except ValueError:
        logger.warning(f"Invalid DOB format: {dob_str}")
        return None


def _metrics_to_local_df(metrics: List[GarminMetrics], headers: List[str]) -> pd.DataFrame:
    rows = []
    for m in metrics:
        row = {}
        for h in headers:
            attr = HEADER_TO_ATTRIBUTE_MAP.get(h)
            val = getattr(m, attr, None) if attr else None
            if isinstance(val, date):
                val = val.isoformat().split("T", 1)[0]
            elif isinstance(val, float):
                val = round(val, 1) if "VO2 Max" in h else round(val, 2)
            row[h] = val
        rows.append(row)
    return pd.DataFrame(rows, columns=headers)


def _save_local_csv_merged(
    csv_path: Path,
    new_df: pd.DataFrame,
    dedup_col: str,
    sort_date_col: str = "Date (YYYY-MM-DD)",
    sort_date_desc: bool = True,
):
    """Writes or safely merges a local CSV without creating duplicate rows."""
    if csv_path.exists() and csv_path.stat().st_size > 0:
        existing_df = pd.read_csv(csv_path, low_memory=False)
        combined_df = GoogleDriveClient._merge_dataframes(
            existing_df, new_df, dedup_col=dedup_col, sort_date_col=sort_date_col
        )
    else:
        combined_df = new_df.copy()

    if sort_date_col in combined_df.columns:
        combined_df = combined_df.sort_values(
            by=sort_date_col, ascending=not sort_date_desc, na_position="last"
        )

    combined_df.to_csv(csv_path, index=False)


async def sync(
    email: str,
    password: str,
    start_date: date,
    end_date: date,
    output_type: str,
    profile_data: dict,
    profile_name: str = "",
    data_type: str = "both",
):
    manual_name = profile_data.get("manual_name")
    manual_gender = profile_data.get("manual_gender")
    manual_dob = profile_data.get("manual_dob")

    try:
        garmin_client = GarminClient(
            email,
            password,
            profile_name=profile_name,
            manual_name=manual_name,
            manual_dob=manual_dob,
            manual_gender=manual_gender,
        )
        await garmin_client.authenticate()
    except Exception as e:
        error_str = str(e).lower()
        if "429" in error_str or "too many requests" in error_str:
            print("\n429 RATE LIMIT DETECTED DURING LOGIN! Stopping immediately.\n")
            sys.exit(1)
        logger.error(f"Authentication failed for {profile_name}: {e}")
        raise Exception(f"Authentication failed for {profile_name}") from e

    logger.info(
        f"[{profile_name}] Fetching metrics from {start_date.isoformat()} to {end_date.isoformat()} (Mode: {data_type})..."
    )
    metrics_to_write: List[GarminMetrics] = []
    current_date = start_date

    file_prefix = ""
    if profile_name == "USER1":
        file_prefix = "drw_"
    elif profile_name == "USER2":
        file_prefix = "aflw_"

    while current_date <= end_date:
        logger.info(f"[{profile_name}] Fetching metrics for {current_date.isoformat()}")
        daily_metrics = await garmin_client.get_metrics(current_date, data_type=data_type)

        if manual_name:
            daily_metrics.user_name = manual_name
        if manual_gender:
            daily_metrics.user_gender = manual_gender

        current_age = calculate_age(manual_dob, current_date)
        if current_age is not None:
            daily_metrics.user_age = current_age

        if data_type in ["summary", "both"]:
            local_now = get_local_time()
            today = local_now.date()
            is_incomplete_day = current_date > today or (
                current_date == today and local_now.hour < 18
            )

            if is_incomplete_day:
                # Mask intraday-changing metrics until the evening/overnight final sync
                for field_name in INTRADAY_PENDING_FIELDS:
                    setattr(daily_metrics, field_name, "PENDING")

                # Avoid stamping premature 0.0 activity totals before the day is complete
                if not daily_metrics.activities:
                    for field_name in INTRADAY_ACTIVITY_TOTAL_FIELDS:
                        setattr(daily_metrics, field_name, None)

                # Guard morning-static metrics if overnight sleep has not finalised/synced yet
                sleep_finalised = (
                    daily_metrics.sleep_length is not None
                    or daily_metrics.sleep_score is not None
                )
                if not sleep_finalised:
                    logger.warning(
                        f"[{profile_name}] [{current_date}] Morning sleep data has not finalised on Garmin Connect yet. "
                        "Deferring pre-sync body_battery_max and resting_heart_rate to avoid writing stale overnight values."
                    )
                    daily_metrics.body_battery_max = None
                    daily_metrics.resting_heart_rate = None
                    daily_metrics.training_readiness = None
                else:
                    missing_morning = [
                        name
                        for name, val in [
                            ("sleep_score", daily_metrics.sleep_score),
                            ("sleep_length", daily_metrics.sleep_length),
                            ("resting_heart_rate", daily_metrics.resting_heart_rate),
                            ("overnight_hrv", daily_metrics.overnight_hrv),
                        ]
                        if val is None
                    ]
                    if missing_morning:
                        logger.warning(
                            f"[{profile_name}] [{current_date}] Sleep finalised, but still awaiting: {', '.join(missing_morning)}"
                        )
                    else:
                        logger.info(
                            f"[{profile_name}] [{current_date}] Morning static metrics complete "
                            f"(Sleep={daily_metrics.sleep_score}/{daily_metrics.sleep_length}m, "
                            f"RHR={daily_metrics.resting_heart_rate}, HRV={daily_metrics.overnight_hrv}, "
                            f"MaxBB={daily_metrics.body_battery_max})."
                        )

        metrics_to_write.append(daily_metrics)
        current_date += timedelta(days=1)

    if not metrics_to_write:
        logger.warning(f"[{profile_name}] No metrics fetched. Nothing to write.")
        return

    # Extract activities list
    activities_to_write = []
    for metric in metrics_to_write:
        if metric.activities:
            activities_to_write.extend(metric.activities)

    # === GOOGLE DRIVE (CSV) SYNC ===
    if output_type == "drive":
        folder_id = profile_data.get("drive_folder_id")
        if not folder_id:
            logger.error(f"DRIVE_FOLDER_ID not set for {profile_name}.")
            raise ValueError(f"DRIVE_FOLDER_ID not set for {profile_name}.")

        ensure_credentials_file_exists()

        try:
            drive_client = GoogleDriveClient("credentials/client_secret.json", folder_id)
            if data_type in ["summary", "both"]:
                drive_client.update_csv(
                    f"{file_prefix}garmin_data.csv",
                    metrics_to_write,
                    GENERAL_SUMMARY_HEADERS,
                )
            if data_type in ["activities", "both"] and activities_to_write:
                drive_client.update_activities_csv(
                    f"{file_prefix}garmin_activities_list.csv",
                    activities_to_write,
                    ACTIVITY_HEADERS,
                )
            logger.info(f"[{profile_name}] Google Drive CSV sync completed successfully.")
        except Exception as e:
            logger.error(f"[{profile_name}] Drive Sync Failed: {e}", exc_info=True)
            raise Exception(f"Google Drive sync failed for {profile_name}") from e

    # === LOCAL CSV SYNC ===
    elif output_type == "csv":
        output_dir = Path("./output")
        output_dir.mkdir(parents=True, exist_ok=True)

        if data_type in ["summary", "both"]:
            csv_path = output_dir / f"{file_prefix}garmin_data.csv"
            logger.info(f"Merging metrics into local CSV: {csv_path}")
            summary_df = _metrics_to_local_df(metrics_to_write, GENERAL_SUMMARY_HEADERS)
            _save_local_csv_merged(csv_path, summary_df, dedup_col="Date (YYYY-MM-DD)")

        if data_type in ["activities", "both"] and activities_to_write:
            activities_csv_path = output_dir / f"{file_prefix}garmin_activities_list.csv"
            logger.info(f"Merging activities into local CSV: {activities_csv_path}")
            act_df = pd.DataFrame(activities_to_write, columns=ACTIVITY_HEADERS)
            _save_local_csv_merged(activities_csv_path, act_df, dedup_col="Activity ID")

        logger.info(f"[{profile_name}] Local CSV sync completed.")


def load_user_profiles() -> Dict[str, Dict[str, str]]:
    profiles: Dict[str, Dict[str, str]] = {}
    profile_pattern = re.compile(
        r"^(USER\d+)_(GARMIN_EMAIL|GARMIN_PASSWORD|DRIVE_FOLDER_ID|NAME|DOB|GENDER)$"
    )

    key_map = {
        "GARMIN_EMAIL": "email",
        "GARMIN_PASSWORD": "password",
        "DRIVE_FOLDER_ID": "drive_folder_id",
        "NAME": "manual_name",
        "DOB": "manual_dob",
        "GENDER": "manual_gender",
    }

    for key, value in os.environ.items():
        match = profile_pattern.match(key)
        if match:
            profile_name, var_type = match.groups()
            if profile_name not in profiles:
                profiles[profile_name] = {}
            if var_type in key_map:
                profiles[profile_name][key_map[var_type]] = value

    return dict(sorted(profiles.items()))


async def interactive_mode():
    print("\n" + "=" * 60)
    print("Welcome to GarminGo Interactive Mode!")
    print("=" * 60 + "\n")

    user_profiles = load_user_profiles()
    if not user_profiles:
        print("No user profiles found in .env file.")
        return

    print("Select Output Type:")
    print("1. Local CSV")
    print("2. Google Drive")
    out_choice = input("Enter choice (1 or 2): ").strip()
    output_type = "drive" if out_choice == "2" else "csv"

    print("\nSelect Data to Sync:")
    print("1. Both (Summary & Activities)")
    print("2. Summary Data Only")
    print("3. Activities Data Only")
    dt_choice = input("Enter choice (1, 2, or 3): ").strip()
    data_type = "summary" if dt_choice == "2" else "activities" if dt_choice == "3" else "both"

    print("\nAvailable User Profiles:")
    profile_keys = sorted(user_profiles.keys())
    for i, key in enumerate(profile_keys):
        email_display = user_profiles[key].get("email", "Unknown")
        print(f"{i + 1}. {key} ({email_display})")

    try:
        p_idx = int(input(f"Select profile number (1-{len(profile_keys)}): ").strip()) - 1
        if 0 <= p_idx < len(profile_keys):
            selected_profile_name = profile_keys[p_idx]
            selected_profile_data = user_profiles[selected_profile_name]
        else:
            print("Invalid selection.")
            return
    except ValueError:
        print("Invalid input.")
        return

    print(f"\nSelected Profile: {selected_profile_name}")
    start_str = input("Enter start date (YYYY-MM-DD): ").strip()
    end_str = input("Enter end date (YYYY-MM-DD): ").strip()

    try:
        start_date = datetime.strptime(start_str, "%Y-%m-%d").date()
        end_date = datetime.strptime(end_str, "%Y-%m-%d").date()
    except ValueError:
        print("Invalid date format. Use YYYY-MM-DD.")
        return

    await sync(
        email=selected_profile_data["email"],
        password=selected_profile_data["password"],
        start_date=start_date,
        end_date=end_date,
        output_type=output_type,
        profile_data=selected_profile_data,
        profile_name=selected_profile_name,
        data_type=data_type,
    )


async def run_automated_sync():
    user_profiles = load_user_profiles()
    if not user_profiles:
        logger.error("No user profiles found in environment variables.")
        sys.exit(1)

    data_type = os.getenv("SYNC_DATA_TYPE", "both")

    local_time = get_local_time()
    today = local_time.date()

    # Determine date range based on local time (Europe/London)
    if local_time.hour < 6 or (local_time.hour == 6 and local_time.minute < 30):
        # Overnight finalisation (00:00 - 06:29 local): finalise yesterday and day before yesterday
        start_target = today - timedelta(days=2)
        end_target = today - timedelta(days=1)
    else:
        # Daytime/morning sync (06:30 - 23:59 local): sync today (plus yesterday if requested)
        include_yesterday = os.getenv("MORNING_INCLUDE_YESTERDAY", "false").lower() == "true"
        start_target = today - timedelta(days=1) if include_yesterday else today
        end_target = today

    logger.info(
        f"--- Starting Daily Sync for {len(user_profiles)} Profiles "
        f"(Local: {local_time.strftime('%Y-%m-%d %H:%M %Z')} | Target: {start_target} to {end_target} | Mode: {data_type}) ---"
    )

    profiles_list = list(user_profiles.items())
    has_errors = False

    for index, (profile_name, profile_data) in enumerate(profiles_list):
        logger.info(f"Processing {profile_name}...")
        try:
            await sync(
                email=profile_data["email"],
                password=profile_data["password"],
                start_date=start_target,
                end_date=end_target,
                output_type="drive",
                profile_data=profile_data,
                profile_name=profile_name,
                data_type=data_type,
            )
        except Exception as e:
            logger.error(f"Failed to sync {profile_name}: {e}")
            has_errors = True

        if index < len(profiles_list) - 1:
            delay = random.randint(45, 90)
            logger.info(
                f"Sleeping for {delay} seconds before processing the next profile to avoid security triggers..."
            )
            await asyncio.sleep(delay)

    if has_errors:
        logger.error("One or more profiles failed to sync successfully. Exiting with error code 1.")
        sys.exit(1)


@app.command(name="cli-sync")
def cli_sync(
    start_date: datetime = typer.Option(..., help="Start date YYYY-MM-DD."),
    end_date: datetime = typer.Option(..., help="End date YYYY-MM-DD."),
    profile: str = typer.Option("ALL", help="Profile from .env (e.g., USER1, USER2, ALL)."),
    output_type: str = typer.Option("drive", help="'drive' or 'csv'."),
    data_type: str = typer.Option("both", help="'summary', 'activities', or 'both'."),
):
    user_profiles = load_user_profiles()

    if profile.upper() == "ALL":
        logger.info(
            f"--- Starting CLI Sync for ALL Profiles ({start_date.date()} to {end_date.date()} | Mode: {data_type}) ---"
        )

        async def run_all():
            profiles_list = list(user_profiles.items())
            has_errors = False
            for index, (p_name, p_data) in enumerate(profiles_list):
                logger.info(f"Processing {p_name}...")
                try:
                    await sync(
                        email=p_data.get("email"),
                        password=p_data.get("password"),
                        start_date=start_date.date(),
                        end_date=end_date.date(),
                        output_type=output_type,
                        profile_data=p_data,
                        profile_name=p_name,
                        data_type=data_type,
                    )
                except Exception as e:
                    logger.error(f"Failed to sync {p_name}: {e}")
                    has_errors = True

                if index < len(profiles_list) - 1:
                    delay = random.randint(45, 90)
                    logger.info(
                        f"Sleeping for {delay} seconds before processing the next profile to avoid security triggers..."
                    )
                    await asyncio.sleep(delay)

            if has_errors:
                logger.error("One or more profiles failed during CLI sync. Exiting with error code 1.")
                sys.exit(1)

        asyncio.run(run_all())

    else:
        selected_profile_data = user_profiles.get(profile)

        if not selected_profile_data:
            logger.error(f"Profile '{profile}' not found.")
            sys.exit(1)

        asyncio.run(
            sync(
                email=selected_profile_data.get("email"),
                password=selected_profile_data.get("password"),
                start_date=start_date.date(),
                end_date=end_date.date(),
                output_type=output_type,
                profile_data=selected_profile_data,
                profile_name=profile,
                data_type=data_type,
            )
        )


@app.command(name="automated")
def automated_sync_cmd():
    asyncio.run(run_automated_sync())


def main():
    env_file_path = find_dotenv(usecwd=True)
    if env_file_path:
        load_dotenv(dotenv_path=env_file_path)

    if len(sys.argv) > 1:
        app()
    else:
        if os.getenv("GITHUB_ACTIONS") == "true" or os.getenv("CI") == "true":
            logger.info("Automated environment detected. Running batch sync for ALL users...")
            asyncio.run(run_automated_sync())
        else:
            try:
                asyncio.run(interactive_mode())
            except KeyboardInterrupt:
                print("\nOperation cancelled.")


if __name__ == "__main__":
    main()
