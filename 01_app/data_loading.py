"""Laden und Vorbereiten der Daten (Ladesäulenregister, Geodaten, KBA-Bestand).

Alle Loader sind mit ``@st.cache_data(ttl=3600)`` versehen und werden somit
stündlich aufgefrischt.
"""

import os
from io import BytesIO
from pathlib import Path

import boto3
import geopandas as gpd
import pandas as pd
import streamlit as st

from config import (
    HPC_THRESHOLD_KW,
    KAT_HPC,
    KAT_NORMAL,
    KAT_SCHNELL,
    SCHNELL_THRESHOLD_KW,
    SIMPLIFY_TOLERANCE,
    TARGET_CRS,
)

PROJECT_ROOT = Path(__file__).parent.parent

# Object keys in the R2 bucket, written by the ETL scripts in etl/ (see
# etl/r2_storage.md). Credentials come from environment variables or the
# Streamlit secrets (see _r2_setting).
CHARGING_KEY = "bnetza/combined_ladestation_ladepunkt.parquet"
KBA_KEY = "kba/kba_ev_bestand.parquet"
SHAPEFILE = (
    PROJECT_ROOT
    / "02_data/02_meta_data/vg250_01-01.gk3.shape.ebenen/vg250_ebenen_0101/VG250_KRS.shp"
)


def _r2_setting(name: str) -> str:
    """Return one R2 setting from the environment or the Streamlit secrets.

    Locally the values come from ``.env`` (``uv run --env-file .env``), on
    Streamlit Cloud from the app secrets.

    :param name: variable name, e.g. ``R2_ENDPOINT``
    :return: the configured value
    :raises KeyError: if the setting is missing in both places
    """
    value = os.environ.get(name)
    if value:
        return value
    try:
        return st.secrets[name]
    except (KeyError, FileNotFoundError, st.errors.StreamlitSecretNotFoundError) as exc:
        raise KeyError(f"R2-Zugangsdaten fehlen: {name}") from exc


def _read_r2_parquet(key: str) -> tuple[pd.DataFrame, str | None]:
    """Read a parquet object from R2 together with its data date.

    :param key: object key
    :return: DataFrame and the ``datenstand`` metadata (None if not set)
    """
    client = boto3.client(
        "s3",
        endpoint_url=_r2_setting("R2_ENDPOINT"),
        aws_access_key_id=_r2_setting("R2_ACCESS_KEY_ID"),
        aws_secret_access_key=_r2_setting("R2_SECRET_ACCESS_KEY"),
        region_name="auto",
    )
    obj = client.get_object(Bucket=_r2_setting("R2_BUCKET"), Key=key)
    df = pd.read_parquet(BytesIO(obj["Body"].read()))
    return df, obj.get("Metadata", {}).get("datenstand")


def _leistungskategorie(leistung):
    """Ordnet eine Ladeleistung (kW) einer der drei Kategorien zu."""
    if leistung >= HPC_THRESHOLD_KW:
        return KAT_HPC
    elif leistung > SCHNELL_THRESHOLD_KW:
        return KAT_SCHNELL
    else:
        return KAT_NORMAL


def _aggregate_to_ladepunkte(df: pd.DataFrame) -> pd.DataFrame:
    """Aggregate connector rows to one row per charging point (EVSE).

    The parquet stores one row per connector (`ladepunkt_id` formatted as
    ``<evse_key>#<connector_type>``). Grouping by station and EVSE key ensures
    that charging points with multiple connectors are only counted once, using
    their maximum connector power and combined plug types.

    :param df: Connector-level DataFrame read from the charging parquet.
    :return: DataFrame with one row per charging point (EVSE).
    """
    evse_key = df["ladepunkt_id"].astype(str).str.split("#").str[0].str.strip()
    df = df.assign(_evse_key=evse_key)
    keys = ["ladestation_id", "_evse_key"]

    base = df.drop_duplicates(subset=keys).copy()
    base["LadeleistungInKW"] = (
        df.groupby(keys, sort=False, dropna=False)["LadeleistungInKW"]
        .max()
        .to_numpy()
    )

    multi_mask = df.duplicated(subset=keys, keep=False)
    if multi_mask.any():
        combined_stecker = (
            df.loc[multi_mask]
            .groupby(keys, sort=False, dropna=False)["Steckertyp"]
            .agg(lambda s: ", ".join(dict.fromkeys(s.dropna().astype(str))))
        )
        base_idx = base.set_index(keys).index
        matched = base_idx.isin(combined_stecker.index)
        base.loc[matched, "Steckertyp"] = combined_stecker.reindex(
            base_idx[matched]
        ).to_numpy()

    return base.drop(columns=["_evse_key"]).reset_index(drop=True)


@st.cache_data(ttl=3600)
def load_data():
    """Load the charging register, aggregate to charging points, and add derived columns.

    :return: Prepared charging-point DataFrame and its data date, or
        ``(None, None)`` if the file cannot be read from R2.
    """
    try:
        df, datenstand = _read_r2_parquet(CHARGING_KEY)
    except Exception as exc:
        st.error(f"FEHLER: Ladepunkt-Daten konnten nicht aus R2 geladen werden ({exc}).")
        return None, None
    df["Inbetriebnahmedatum"] = pd.to_datetime(df["Inbetriebnahmedatum"], errors="coerce")
    df["Jahr"] = df["Inbetriebnahmedatum"].dt.year
    df.dropna(subset=["Inbetriebnahmedatum", "Bundesland", "KreisKreisfreieStadt"], inplace=True)
    df = _aggregate_to_ladepunkte(df)
    df["Leistungskategorie"] = df["LadeleistungInKW"].apply(_leistungskategorie)
    return df, datenstand


@st.cache_data(ttl=3600)
def load_geodata():
    """Lädt das Kreis-Shapefile, vereinfacht die Geometrien und projiziert nach WGS84."""
    try:
        gdf = gpd.read_file(SHAPEFILE)
        gdf["geometry"] = gdf["geometry"].simplify(
            tolerance=SIMPLIFY_TOLERANCE, preserve_topology=True
        )
        gdf = gdf.to_crs(epsg=TARGET_CRS)
        for col in gdf.columns:
            if pd.api.types.is_datetime64_any_dtype(gdf[col]):
                gdf[col] = gdf[col].astype(str)
        return gdf
    except Exception:
        return None


@st.cache_data(ttl=3600)
def load_kba_data():
    """Lädt den KBA-EV-Bestand (BEV/PHEV je Zulassungsbezirk)."""
    try:
        return _read_r2_parquet(KBA_KEY)[0]
    except Exception:
        return None


def load_all():
    """Lädt alle drei Datenquellen und gibt sie als Tupel zurück.

    :return: Ladepunkte, Datenstand der Ladepunkte, Kreisgeometrien, KBA-Bestand
    """
    df, datenstand = load_data()
    return df, datenstand, load_geodata(), load_kba_data()
