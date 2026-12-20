import io
import logging
from datetime import date
from typing import List, Optional

import numpy as np
import pandas as pd
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

from .config import HEADER_TO_ATTRIBUTE_MAP

logger = logging.getLogger(__name__)
SCOPES = ["https://www.googleapis.com/auth/drive"]
PLACEHOLDER_NULLS = ["NA", "N/A", "NaN", "nan", "None", "null", ""]


def _parse_iso_date_series(series: pd.Series) -> pd.Series:
    """Parses mixed YYYY-MM-DD and DD/MM/YYYY date strings safely to UTC Timestamps."""
    s_str = series.astype(str).str.strip().str.split("T").str[0].str.split(" ").str[0]
    parsed = pd.to_datetime(s_str, format="%Y-%m-%d", errors="coerce", utc=True)

    missing_mask = (
        parsed.isna()
        & series.notna()
        & ~s_str.str.lower().isin(["nan", "none", "", "null", "nat"])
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


def _normalise_key_series(series: pd.Series, is_date: bool) -> pd.Series:
    """Normalises deduplication keys so existing and incoming DataFrames always align."""
    if is_date:
        parsed = _parse_iso_date_series(series)
        out = series.astype(str).str.strip()
        valid = parsed.notna()
        out.loc[valid] = parsed.loc[valid].dt.strftime("%Y-%m-%d")
        return out

    # Non-date keys (e.g. Activity ID): normalise 12345.0 -> "12345"
    def _clean_id(val):
        if pd.isna(val):
            return np.nan
        s = str(val).strip()
        if s == "" or s.lower() in ("nan", "none", "null"):
            return np.nan
        try:
            f = float(s)
            if f.is_integer():
                return str(int(f))
        except ValueError:
            pass
        return s

    return series.apply(_clean_id)


def _strip_string_cells(df: pd.DataFrame) -> pd.DataFrame:
    """Strips leading/trailing whitespace from all object/string columns."""
    out = df.copy()
    for col in out.columns:
        if pd.api.types.is_object_dtype(out[col]) or pd.api.types.is_string_dtype(out[col]):
            out[col] = out[col].map(lambda v: v.strip() if isinstance(v, str) else v)
    return out


class GoogleDriveClient:
    def __init__(self, credentials_path: str, folder_id: str):
        self.credentials = Credentials.from_service_account_file(
            credentials_path, scopes=SCOPES
        )
        self.service = build("drive", "v3", credentials=self.credentials)
        self.folder_id = folder_id

    def _find_in_folder(self, filename: str, target_folder_id: str) -> Optional[str]:
        safe_filename = filename.replace("'", "\\'")
        query = (
            f"name = '{safe_filename}' and '{target_folder_id}' in parents and trashed = false"
        )
        results = (
            self.service.files()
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

    def _get_file_id(self, filename: str) -> Optional[str]:
        # 1. Check the configured folder directly
        file_id = self._find_in_folder(filename, self.folder_id)
        if file_id:
            return file_id

        # 2. Fallback: check immediate sub-folders without mutating self.folder_id
        folder_query = (
            f"mimeType = 'application/vnd.google-apps.folder' "
            f"and '{self.folder_id}' in parents and trashed = false"
        )
        folder_results = (
            self.service.files()
            .list(
                q=folder_query,
                fields="files(id, name)",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute(num_retries=5)
        )

        for subfolder in folder_results.get("files", []):
            sub_id = subfolder["id"]
            file_id = self._find_in_folder(filename, sub_id)
            if file_id:
                logger.info(
                    f"Found '{filename}' in sub-folder '{subfolder['name']}'."
                )
                return file_id

        return None

    def _metrics_to_df(self, metrics: List, headers: List[str]) -> pd.DataFrame:
        data = []
        for m in metrics:
            row = {}
            for h in headers:
                attr = HEADER_TO_ATTRIBUTE_MAP.get(h)

                if not attr and h == "Date (YYYY-MM-DD)":
                    attr = HEADER_TO_ATTRIBUTE_MAP.get("Date")

                val = getattr(m, attr, None) if attr else None

                if isinstance(val, date):
                    val = val.isoformat()
                    if "T" in val:
                        val = val.split("T", 1)[0]
                elif isinstance(val, float):
                    if "VO2 Max" in h:
                        val = round(val, 1)
                    else:
                        val = round(val, 2)

                row[h] = val
            data.append(row)
        return pd.DataFrame(data, columns=headers)

    def update_csv(
        self,
        filename: str,
        metrics: List,
        headers: List[str],
        sort_date_desc: bool = True,
    ):
        new_df = self._metrics_to_df(metrics, headers)
        if new_df.empty:
            return

        self._upload_df(
            filename,
            new_df,
            dedup_col="Date (YYYY-MM-DD)",
            sort_date_col="Date (YYYY-MM-DD)",
            sort_date_desc=sort_date_desc,
        )

    def update_activities_csv(
        self,
        filename: str,
        activities: List[dict],
        headers: List[str],
        sort_date_desc: bool = True,
    ):
        if not activities:
            return
        new_df = pd.DataFrame(activities, columns=headers)
        if new_df.empty:
            return
        self._upload_df(
            filename,
            new_df,
            dedup_col="Activity ID",
            sort_date_col="Date (YYYY-MM-DD)",
            sort_date_desc=sort_date_desc,
        )

    @staticmethod
    def _merge_dataframes(
        existing_df: pd.DataFrame,
        new_df: pd.DataFrame,
        dedup_col: str,
        sort_date_col: str,
    ) -> pd.DataFrame:
        """
        Safely merges new_df into existing_df with 3-tier cell priority on updated rows:
          1. Real (non-null, non-PENDING) values in new_df
          2. Real (non-null, non-PENDING) values in existing_df
          3. 'PENDING' placeholders in new_df
        Untouched historical rows in existing_df are preserved intact.
        """
        existing_clean = existing_df.copy()
        existing_clean.columns = existing_clean.columns.str.strip()
        existing_clean = existing_clean.loc[
            :, ~existing_clean.columns.str.contains("^Unnamed")
        ]
        existing_clean = _strip_string_cells(existing_clean)

        new_clean = new_df.copy()
        new_clean.columns = new_clean.columns.str.strip()
        new_clean = _strip_string_cells(new_clean)

        # Standardise date column on both frames before indexing
        if sort_date_col in existing_clean.columns:
            existing_clean[sort_date_col] = _normalise_key_series(
                existing_clean[sort_date_col], is_date=True
            )
        if sort_date_col in new_clean.columns:
            new_clean[sort_date_col] = _normalise_key_series(
                new_clean[sort_date_col], is_date=True
            )

        is_date_key = dedup_col == sort_date_col
        existing_clean[dedup_col] = _normalise_key_series(
            existing_clean[dedup_col], is_date=is_date_key
        )
        new_clean[dedup_col] = _normalise_key_series(
            new_clean[dedup_col], is_date=is_date_key
        )

        # Drop missing keys and deduplicate BEFORE set_index to prevent ValueError
        existing_clean = existing_clean.dropna(subset=[dedup_col])
        new_clean = new_clean.dropna(subset=[dedup_col])
        existing_clean = existing_clean.drop_duplicates(subset=[dedup_col], keep="first")
        new_clean = new_clean.drop_duplicates(subset=[dedup_col], keep="last")

        # Align schemas to expected columns from new_clean
        target_cols = list(new_clean.columns)
        for col in target_cols:
            if col not in existing_clean.columns:
                existing_clean[col] = np.nan
        existing_clean = existing_clean[target_cols]

        # Normalise explicit null placeholders
        new_vals = new_clean.replace(PLACEHOLDER_NULLS, np.nan)
        existing_vals = existing_clean.replace(PLACEHOLDER_NULLS, np.nan)

        existing_idx = existing_vals.set_index(dedup_col)
        new_idx = new_vals.set_index(dedup_col)

        # Separate real values from 'PENDING' placeholders
        new_real = new_idx.replace("PENDING", np.nan)
        new_pending = new_idx.where(new_idx == "PENDING", np.nan)

        # Clear stale 'PENDING' in existing_idx ONLY for rows being refreshed in new_idx
        existing_for_merge = existing_idx.copy()
        overlap_keys = existing_for_merge.index.intersection(new_idx.index)
        if len(overlap_keys) > 0:
            existing_for_merge.loc[overlap_keys] = existing_for_merge.loc[
                overlap_keys
            ].replace("PENDING", np.nan)

        # 3-tier combine: new real -> existing real -> new PENDING
        combined_idx = new_real.combine_first(existing_for_merge).combine_first(new_pending)
        combined_df = combined_idx.reset_index()

        valid_cols = [col for col in target_cols if col in combined_df.columns]
        return combined_df[valid_cols]

    def _upload_df(
        self,
        filename: str,
        new_df: pd.DataFrame,
        dedup_col: str,
        sort_date_col: str,
        sort_date_desc: bool,
    ):
        file_id = self._get_file_id(filename)

        if file_id:
            content = self.service.files().get_media(fileId=file_id).execute(num_retries=5)
            existing_df = pd.read_csv(io.BytesIO(content), low_memory=False)
            combined_df = self._merge_dataframes(
                existing_df, new_df, dedup_col=dedup_col, sort_date_col=sort_date_col
            )
        else:
            combined_df = _strip_string_cells(new_df.copy())
            combined_df.columns = combined_df.columns.str.strip()
            combined_df = combined_df.replace(PLACEHOLDER_NULLS, np.nan)

        # === DATE PARSING, DEDUPLICATION & SORTING ===
        if sort_date_col in combined_df.columns:
            combined_df["_temp_date"] = _parse_iso_date_series(combined_df[sort_date_col])

            valid_dates = combined_df["_temp_date"].notna()
            combined_df.loc[valid_dates, sort_date_col] = combined_df.loc[
                valid_dates, "_temp_date"
            ].dt.strftime("%Y-%m-%d")

            if dedup_col in combined_df.columns:
                combined_df = combined_df.drop_duplicates(subset=[dedup_col], keep="last")

            cutoff_date = pd.Timestamp.now(tz="UTC").normalize() - pd.Timedelta(days=36525)
            valid_mask = combined_df["_temp_date"].isna() | (
                combined_df["_temp_date"] >= cutoff_date
            )
            combined_df = combined_df[valid_mask]

            combined_df = combined_df.sort_values(
                by="_temp_date",
                ascending=not sort_date_desc,
                na_position="last",
            ).drop(columns=["_temp_date"])
        else:
            if dedup_col in combined_df.columns:
                combined_df = combined_df.drop_duplicates(subset=[dedup_col], keep="last")

        # Upload
        csv_buffer = io.StringIO()
        combined_df.to_csv(csv_buffer, index=False)
        media_body = MediaIoBaseUpload(
            io.BytesIO(csv_buffer.getvalue().encode("utf-8")),
            mimetype="text/csv",
            resumable=True,
        )

        if file_id:
            logger.info(f"Updating CSV: {filename}")
            self.service.files().update(
                fileId=file_id,
                media_body=media_body,
                supportsAllDrives=True,
            ).execute(num_retries=5)
        else:
            logger.info(f"Creating CSV: {filename}")
            file_metadata = {
                "name": filename,
                "parents": [self.folder_id],
                "mimeType": "text/csv",
            }
            self.service.files().create(
                body=file_metadata,
                media_body=media_body,
                supportsAllDrives=True,
            ).execute(num_retries=5)
