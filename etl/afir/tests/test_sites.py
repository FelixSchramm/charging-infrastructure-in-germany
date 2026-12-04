"""Unit tests for AGS district assignment and BNetzA register matching (#86)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import geopandas as gpd
import pandas as pd
import pytest

from etl.afir import sites as sites_mod
from etl.afir.parser.parse_static import (
    POINT_COLUMNS,
    _empty_points_df,
    load_payload,
    parse_static,
)
from etl.afir.sites import (
    COORDS_MATCH_RADIUS_M,
    SITE_ENRICHMENT_COLUMNS,
    enrich_ags,
    enrich_sites,
    load_bnetza_register,
    match_bnetza,
    match_summary,
    operators_match,
    power_class,
)
from etl.bnetza import update_data as bnetza_update

FIXTURES = Path(__file__).parent / "fixtures"


def _make_sites_df(rows: list[dict[str, Any]]) -> pd.DataFrame:
    """Build a minimal ``parse_static``-shaped DataFrame for matching tests.

    :param rows: list of partial point dicts
    :return: DataFrame with all :data:`POINT_COLUMNS`
    """
    defaults: dict[str, Any] = {
        "offer_id": "offer-a",
        "table_idg": "tbl-1",
        "site_idg": "site-1",
        "station_idg": "st-1",
        "refill_point_idg": "rp-1",
        "refill_point_version": "1",
        "evse_id": None,
        "evse_id_source": None,
        "station_id_bnetza": None,
        "operator_id": None,
        "latitude": float("nan"),
        "longitude": float("nan"),
        "postcode": None,
        "max_power_kw": float("nan"),
        "connector_types": None,
        "last_updated": pd.NaT,
    }
    full_rows = [{**defaults, **row} for row in rows]
    df = pd.DataFrame(full_rows, columns=POINT_COLUMNS)
    df["last_updated"] = pd.to_datetime(df["last_updated"], utc=True)
    return df


def _make_register_df(rows: list[dict[str, Any]]) -> pd.DataFrame:
    """Build a synthetic BNetzA register DataFrame with official schema columns.

    :param rows: list of register connector rows
    :return: DataFrame matching the R2 BNetzA register columns
    """
    defaults: dict[str, Any] = {
        "ladestation_id": 100001,
        "ladepunkt_id": "100001-0#CCS",
        "Betreiber": "Tesla Germany GmbH",
        "BetreiberBereinigt": "Tesla Germany GmbH",
        "Breitengrad": 53.55108,
        "Laengengrad": 9.99368,
        "PLZ": "20095",
        "LadeleistungInKW": 250.0,
        "ArtLadeeinrichtung": "Schnellladeeinrichtung",
    }
    return pd.DataFrame([{**defaults, **row} for row in rows])


def test_enrich_ags_three_coordinates_inside_border_and_missing(
    monkeypatch: pytest.MonkeyPatch,
):
    """Assigns AGS/Kreis/Bundesland inside Germany and keeps border/missing as None."""
    calls: list[int] = []
    real_add_ags = bnetza_update.add_ags

    def spy_add_ags(df: pd.DataFrame) -> pd.DataFrame:
        calls.append(len(df))
        return real_add_ags(df)

    monkeypatch.setattr(bnetza_update, "add_ags", spy_add_ags)

    # Extract an exact boundary vertex of Berlin so ``within`` is guaranteed False.
    berlin_geom = (
        gpd.read_file(bnetza_update.SHAPEFILE)
        .to_crs("EPSG:4326")
        .loc[lambda d: d["AGS"] == "11000", "geometry"]
        .iloc[0]
    )
    boundary_lon, boundary_lat = berlin_geom.boundary.coords[0]

    df = _make_sites_df(
        [
            {
                "refill_point_idg": "inside-berlin",
                "latitude": 52.52008,
                "longitude": 13.40490,
            },
            {
                "refill_point_idg": "border-exact",
                "latitude": boundary_lat,
                "longitude": boundary_lon,
            },
            {
                "refill_point_idg": "outside-basel",
                "latitude": 47.5596,
                "longitude": 7.5886,
            },
            {
                "refill_point_idg": "missing-coords",
                "latitude": float("nan"),
                "longitude": float("nan"),
            },
        ]
    )

    out = enrich_ags(df)

    assert calls == [4], "must reuse etl.bnetza.update_data.add_ags"
    assert len(out) == 4
    assert out.loc[0, "ags"] == "11000"
    assert out.loc[0, "kreis"] == "Berlin"
    assert out.loc[0, "bundesland"] == "Berlin"

    for idx in (1, 2, 3):
        assert pd.isna(out.loc[idx, "ags"])
        assert pd.isna(out.loc[idx, "kreis"])
        assert pd.isna(out.loc[idx, "bundesland"])


def test_enrich_ags_empty_and_missing_shapefile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Empty frames and missing shapefiles keep rows with ``None`` AGS columns."""
    empty_out = enrich_ags(_empty_points_df())
    assert empty_out.empty
    assert list(empty_out.columns) == [*POINT_COLUMNS, "ags", "kreis", "bundesland"]

    monkeypatch.setattr(bnetza_update, "SHAPEFILE", tmp_path / "missing.shp")
    df = _make_sites_df(
        [{"refill_point_idg": "rp-1", "latitude": 52.52, "longitude": 13.40}]
    )
    out = enrich_ags(df)
    assert len(out) == 1
    assert pd.isna(out.loc[0, "ags"])
    assert pd.isna(out.loc[0, "kreis"])
    assert pd.isna(out.loc[0, "bundesland"])

    # Blank ARS strings must normalize to None rather than "00000".
    monkeypatch.setattr(
        bnetza_update,
        "add_ags",
        lambda frame: frame.assign(ARS=["   "]),
    )
    blank_out = enrich_ags(df)
    assert pd.isna(blank_out.loc[0, "ags"])
    assert pd.isna(blank_out.loc[0, "kreis"])
    assert pd.isna(blank_out.loc[0, "bundesland"])


def test_match_bnetza_stage1_station_id_and_unique_point_powers():
    """Stage 1 matches EnBW-like station_id_bnetza and disambiguates points by power."""
    sites, _ = parse_static(load_payload(FIXTURES / "stat_enbw_like.json"), "stat-enbw")
    # Register has numeric int ID (official API format) and one multi-connector EVSE.
    register = _make_register_df(
        [
            {
                "ladestation_id": 9900123,
                "ladepunkt_id": "9900123-0#DC Kupplung Combo",
                "BetreiberBereinigt": "EnBW mobility+ AG und Co. KG",
                "Breitengrad": 48.77845,
                "Laengengrad": 9.18001,
                "PLZ": "70173",
                "LadeleistungInKW": 300.0,
            },
            {
                "ladestation_id": 9900123,
                "ladepunkt_id": "9900123-0#CHAdeMO",
                "BetreiberBereinigt": "EnBW mobility+ AG und Co. KG",
                "Breitengrad": 48.77845,
                "Laengengrad": 9.18001,
                "PLZ": "70173",
                "LadeleistungInKW": 50.0,
            },
            {
                "ladestation_id": 9900123,
                "ladepunkt_id": "9900123-1#AC Steckdose Typ 2",
                "BetreiberBereinigt": "EnBW mobility+ AG und Co. KG",
                "Breitengrad": 48.77845,
                "Laengengrad": 9.18001,
                "PLZ": "70173",
                "LadeleistungInKW": 22.0,
            },
        ]
    )

    out = match_bnetza(sites, register)

    assert len(out) == 2
    assert (out["match_method"] == "station_id").all()
    assert (out["bnetza_ladestation_id"] == "9900123").all()
    assert out["match_distance_m"].iloc[0] == pytest.approx(0.0, abs=0.1)

    hpc_row = out.loc[out["max_power_kw"] == 300.0].iloc[0]
    ac_row = out.loc[out["max_power_kw"] == 22.0].iloc[0]
    assert hpc_row["bnetza_ladepunkt_id"] == "9900123-0#DC Kupplung Combo"
    assert ac_row["bnetza_ladepunkt_id"] == "9900123-1#AC Steckdose Typ 2"


def test_match_bnetza_stage2_tesla_coords_station_only_when_points_ambiguous():
    """Tesla-like station without station_id_bnetza matches within 50 m by coords."""
    sites = _make_sites_df(
        [
            {
                "offer_id": "stat-tesla",
                "station_idg": "tsl-st-1",
                "refill_point_idg": f"DE*TSL*E0P16X{i}",
                "evse_id": f"DE*TSL*E0P16X{i}",
                "station_id_bnetza": None,
                "operator_id": "DE*TSL",
                "latitude": 53.55108,
                "longitude": 9.99368,
                "postcode": "20095",
                "max_power_kw": 250.0,
            }
            for i in (1, 2, 3)
        ]
    )
    # Register station shifted ~22 m north (0.0002 deg lat ~ 22.2 m).
    register = _make_register_df(
        [
            {
                "ladestation_id": "500123",
                "ladepunkt_id": f"500123-{i}#CCS",
                "BetreiberBereinigt": "Tesla Germany GmbH",
                "Breitengrad": 53.55128,
                "Laengengrad": 9.99368,
                "PLZ": "20095",
                "LadeleistungInKW": 250.0,
            }
            for i in range(3)
        ]
    )

    out = match_bnetza(sites, register)

    assert (out["match_method"] == "coords").all()
    assert (out["bnetza_ladestation_id"] == "500123").all()
    assert 15.0 < out["match_distance_m"].iloc[0] < COORDS_MATCH_RADIUS_M
    # All three points are 250 kW without register EVSE IDs -> station-only match.
    assert out["bnetza_ladepunkt_id"].isna().all()


def test_match_bnetza_two_candidates_in_radius_uses_plz_then_distance():
    """Multiple candidates within 50 m narrow by PLZ first, then nearest distance."""
    site_plz = _make_sites_df(
        [
            {
                "offer_id": "stat-tesla",
                "station_idg": "st-plz",
                "refill_point_idg": "rp-1",
                "operator_id": "DE*TSL",
                "latitude": 53.55108,
                "longitude": 9.99368,
                "postcode": "20095",
                "max_power_kw": 250.0,
            }
        ]
    )
    # Candidate 600001 is closer (~11 m), wrong PLZ; 600002 is ~33 m, matching PLZ.
    register_diff_plz = _make_register_df(
        [
            {
                "ladestation_id": 600001,
                "ladepunkt_id": "600001-0#CCS",
                "BetreiberBereinigt": "Tesla Germany GmbH",
                "Breitengrad": 53.55118,
                "Laengengrad": 9.99368,
                "PLZ": "20097",
                "LadeleistungInKW": 250.0,
            },
            {
                "ladestation_id": 600002,
                "ladepunkt_id": "600002-0#CCS",
                "BetreiberBereinigt": "Tesla Germany GmbH",
                "Breitengrad": 53.55138,
                "Laengengrad": 9.99368,
                "PLZ": "20095",
                "LadeleistungInKW": 250.0,
            },
        ]
    )

    out_plz = match_bnetza(site_plz, register_diff_plz)
    assert out_plz.loc[0, "match_method"] == "coords"
    assert out_plz.loc[0, "bnetza_ladestation_id"] == "600002"
    assert out_plz.loc[0, "bnetza_ladepunkt_id"] == "600002-0#CCS"

    # When both candidates share the matching PLZ, the closer station wins.
    register_same_plz = register_diff_plz.copy()
    register_same_plz["PLZ"] = "20095"
    out_nearest = match_bnetza(site_plz, register_same_plz)
    assert out_nearest.loc[0, "match_method"] == "coords"
    assert out_nearest.loc[0, "bnetza_ladestation_id"] == "600001"
    assert out_nearest.loc[0, "match_distance_m"] < out_plz.loc[0, "match_distance_m"]


def test_match_bnetza_no_match_cases_and_format_check(caplog: pytest.LogCaptureFixture):
    """Rejects out-of-radius, wrong-operator, wrong-power-class, and unknown IDs."""
    sites = _make_sites_df(
        [
            # Outside 50 m (~111 m north)
            {
                "station_idg": "too-far",
                "refill_point_idg": "rp-far",
                "operator_id": "DE*TSL",
                "latitude": 53.55208,
                "longitude": 9.99368,
                "postcode": "20095",
                "max_power_kw": 250.0,
            },
            # Within 50 m, wrong operator
            {
                "station_idg": "wrong-op",
                "refill_point_idg": "rp-op",
                "operator_id": "DE*ION",
                "latitude": 53.55108,
                "longitude": 9.99368,
                "postcode": "20095",
                "max_power_kw": 250.0,
            },
            # Within 50 m, same operator, wrong power class (normal vs HPC)
            {
                "station_idg": "wrong-power",
                "refill_point_idg": "rp-pwr",
                "operator_id": "DE*TSL",
                "latitude": 53.55108,
                "longitude": 9.99368,
                "postcode": "20095",
                "max_power_kw": 11.0,
            },
            # Valid numeric station_id_bnetza not in register -> stays none
            {
                "station_idg": "missing-id",
                "refill_point_idg": "rp-mid",
                "station_id_bnetza": "9999999",
                "operator_id": "DE*TSL",
                "latitude": 53.55108,
                "longitude": 9.99368,
                "postcode": "20095",
                "max_power_kw": 250.0,
            },
            # Non-numeric station_id_bnetza -> warns and falls back to Stage 2
            {
                "station_idg": "bad-format",
                "refill_point_idg": "rp-bad",
                "station_id_bnetza": "TSL-INVALID",
                "operator_id": "DE*TSL",
                "latitude": 53.55108,
                "longitude": 9.99368,
                "postcode": "20095",
                "max_power_kw": 250.0,
            },
        ]
    )
    register = _make_register_df(
        [
            {
                "ladestation_id": 500123,
                "ladepunkt_id": "500123-0#CCS",
                "BetreiberBereinigt": "Tesla Germany GmbH",
                "Breitengrad": 53.55108,
                "Laengengrad": 9.99368,
                "PLZ": "20095",
                "LadeleistungInKW": 250.0,
            }
        ]
    )

    with caplog.at_level(logging.INFO, logger="etl.afir.sites"):
        out = match_bnetza(sites, register).set_index("station_idg")

    for sid in ("too-far", "wrong-op", "wrong-power", "missing-id"):
        assert out.loc[sid, "match_method"] == "none"
        assert pd.isna(out.loc[sid, "bnetza_ladestation_id"])
        assert pd.isna(out.loc[sid, "bnetza_ladepunkt_id"])
        assert pd.isna(out.loc[sid, "match_distance_m"])

    # Non-numeric station_id_bnetza warned and fell back to Stage 2 coords match.
    assert out.loc["bad-format", "match_method"] == "coords"
    assert out.loc["bad-format", "bnetza_ladestation_id"] == "500123"
    assert "non-numeric station_id_bnetza" in caplog.text
    assert "BNetzA match offer_id=offer-a" in caplog.text


def test_match_bnetza_point_level_mixed_evse_and_count_mismatch():
    """Resolves unique powers/EVSE IDs; ambiguous cases stay station-only."""
    sites = _make_sites_df(
        [
            # Station 1: [300, 300, 22] -> only 22 kW is unique by power
            {
                "station_idg": "st-mixed",
                "refill_point_idg": "rp-1",
                "station_id_bnetza": "700001",
                "max_power_kw": 300.0,
            },
            {
                "station_idg": "st-mixed",
                "refill_point_idg": "rp-2",
                "station_id_bnetza": "700001",
                "max_power_kw": 300.0,
            },
            {
                "station_idg": "st-mixed",
                "refill_point_idg": "rp-3",
                "station_id_bnetza": "700001",
                "max_power_kw": 22.0,
            },
            # Station 2: count mismatch (1 AFIR vs 2 register) -> station-only
            {
                "station_idg": "st-mismatch",
                "refill_point_idg": "rp-4",
                "station_id_bnetza": "700002",
                "max_power_kw": 150.0,
            },
            # Station 3: register carries real EVSE ID in ladepunkt_id -> exact match
            {
                "station_idg": "st-evse",
                "refill_point_idg": "rp-5",
                "evse_id": "DE*EBW*E100*1",
                "station_id_bnetza": "700003",
                "max_power_kw": 250.0,
            },
            {
                "station_idg": "st-evse",
                "refill_point_idg": "rp-6",
                "evse_id": "DE*EBW*E100*2",
                "station_id_bnetza": "700003",
                "max_power_kw": 250.0,
            },
            # Station 4: matching power, conflicting EVSE IDs -> station-only
            {
                "station_idg": "st-conflict",
                "refill_point_idg": "rp-7",
                "evse_id": "DE*EBW*EOLD",
                "station_id_bnetza": "700004",
                "max_power_kw": 150.0,
            },
        ]
    )
    register = _make_register_df(
        [
            {
                "ladestation_id": 700001,
                "ladepunkt_id": "700001-0#CCS",
                "LadeleistungInKW": 300.0,
            },
            {
                "ladestation_id": 700001,
                "ladepunkt_id": "700001-1#CCS",
                "LadeleistungInKW": 300.0,
            },
            {
                "ladestation_id": 700001,
                "ladepunkt_id": "700001-2#Typ2",
                "LadeleistungInKW": 22.0,
            },
            {
                "ladestation_id": 700002,
                "ladepunkt_id": "700002-0#CCS",
                "LadeleistungInKW": 150.0,
            },
            {
                "ladestation_id": 700002,
                "ladepunkt_id": "700002-1#CCS",
                "LadeleistungInKW": 150.0,
            },
            {
                "ladestation_id": 700003,
                "ladepunkt_id": "DE*EBW*E100*1#CCS",
                "LadeleistungInKW": 250.0,
            },
            {
                "ladestation_id": 700003,
                "ladepunkt_id": "DE*EBW*E100*2#CCS",
                "LadeleistungInKW": 250.0,
            },
            {
                "ladestation_id": 700004,
                "ladepunkt_id": "DE*EBW*ENEW#CCS",
                "LadeleistungInKW": 150.0,
            },
        ]
    )

    out = match_bnetza(sites, register).set_index("refill_point_idg")

    assert pd.isna(out.loc["rp-1", "bnetza_ladepunkt_id"])
    assert pd.isna(out.loc["rp-2", "bnetza_ladepunkt_id"])
    assert out.loc["rp-3", "bnetza_ladepunkt_id"] == "700001-2#Typ2"
    assert out.loc["rp-4", "bnetza_ladestation_id"] == "700002"
    assert pd.isna(out.loc["rp-4", "bnetza_ladepunkt_id"])
    assert out.loc["rp-5", "bnetza_ladepunkt_id"] == "DE*EBW*E100*1#CCS"
    assert out.loc["rp-6", "bnetza_ladepunkt_id"] == "DE*EBW*E100*2#CCS"
    assert out.loc["rp-7", "bnetza_ladestation_id"] == "700004"
    assert pd.isna(out.loc["rp-7", "bnetza_ladepunkt_id"])


def test_match_bnetza_point_level_matches_evse_ids_with_and_without_stars():
    """Match EVSE-IDs regardless of optional ``*`` separators or letter case."""
    sites = _make_sites_df(
        [
            {
                "station_idg": "st-norm",
                "refill_point_idg": "rp-1",
                "evse_id": "DE*SYG*E0000001",
                "station_id_bnetza": "700010",
                "max_power_kw": 22.0,
            },
            {
                "station_idg": "st-norm",
                "refill_point_idg": "rp-2",
                "evse_id": "DE*EBW*E100*1",
                "station_id_bnetza": "700010",
                "max_power_kw": 22.0,
            },
        ]
    )
    register = _make_register_df(
        [
            {
                "ladestation_id": 700010,
                "ladepunkt_id": "desyge0000001#Typ2",
                "LadeleistungInKW": 22.0,
            },
            {
                "ladestation_id": 700010,
                "ladepunkt_id": "DEEBWE1001#Typ2",
                "LadeleistungInKW": 22.0,
            },
        ]
    )

    out = match_bnetza(sites, register).set_index("refill_point_idg")
    assert out.loc["rp-1", "bnetza_ladepunkt_id"] == "desyge0000001#Typ2"
    assert out.loc["rp-2", "bnetza_ladepunkt_id"] == "DEEBWE1001#Typ2"


def test_r2_unavailable_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """Missing credentials, network errors, or missing key return None cleanly."""
    for var in ("R2_ENDPOINT", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"):
        monkeypatch.delenv(var, raising=False)

    with caplog.at_level(logging.WARNING, logger="etl.afir.sites"):
        assert load_bnetza_register() is None
    assert "unavailable from R2" in caplog.text

    monkeypatch.setattr(
        sites_mod,
        "read_parquet",
        lambda _key: (_ for _ in ()).throw(OSError("offline")),
    )
    assert load_bnetza_register() is None

    monkeypatch.setattr(sites_mod, "read_parquet", lambda _key: None)
    assert load_bnetza_register() is None

    # enrich_sites still assigns AGS/Kreis/Bundesland while leaving BNetzA columns None.
    sites = _make_sites_df(
        [{"refill_point_idg": "rp-1", "latitude": 52.52008, "longitude": 13.40490}]
    )
    enriched = enrich_sites(sites, None)
    assert list(enriched.columns) == [*POINT_COLUMNS, *SITE_ENRICHMENT_COLUMNS]
    assert enriched.loc[0, "ags"] == "11000"
    assert enriched.loc[0, "bundesland"] == "Berlin"
    assert pd.isna(enriched.loc[0, "bnetza_ladestation_id"])
    assert pd.isna(enriched.loc[0, "bnetza_ladepunkt_id"])
    assert pd.isna(enriched.loc[0, "match_method"])
    assert pd.isna(enriched.loc[0, "match_distance_m"])


def test_operators_match_and_power_class_and_summary():
    """Verify fuzzy operator rules, power classes, and per-offer summary metrics."""
    assert operators_match("DE*TSL", "Tesla Germany GmbH")
    assert operators_match("DE*EON", "E.ON Drive GmbH")
    assert operators_match("EBW", "EnBW mobility+ AG und Co. KG")
    assert operators_match("Stadtwerke München", "Stadtwerke Muenchen GmbH")
    assert operators_match("Fastned", "Fastnet Deutschland GmbH")
    assert not operators_match("DE*SYA", "SYB Energie GmbH")
    assert not operators_match("Stadtwerke München", "Stadtwerke Hamburg")
    assert not operators_match(None, "Tesla Germany GmbH")

    assert power_class(300.0) == "hpc"
    assert power_class(150.0) == "hpc"
    assert power_class(50.0) == "fast"
    assert power_class(22.0) == "normal"
    assert power_class(None) is None

    df = pd.DataFrame(
        {
            "offer_id": ["a", "a", "b"],
            "match_method": ["station_id", "none", "coords"],
            "bnetza_ladepunkt_id": ["lp-1", None, None],
        }
    )
    summary = match_summary(df).set_index("offer_id")
    assert summary.loc["a", "station_id_pct"] == pytest.approx(50.0)
    assert summary.loc["a", "matched_pct"] == pytest.approx(50.0)
    assert summary.loc["a", "point_matched_pct"] == pytest.approx(50.0)
    assert summary.loc["b", "coords_pct"] == pytest.approx(100.0)
    assert summary.loc["b", "point_matched_pct"] == pytest.approx(0.0)


def test_match_bnetza_register_edge_cases(caplog: pytest.LogCaptureFixture):
    """Handles missing columns, non-numeric register IDs, and ArtLadeeinrichtung."""
    sites = _make_sites_df(
        [
            {
                "station_idg": None,
                "refill_point_idg": "rp-1",
                "station_id_bnetza": "100001",
                "operator_id": "DE*TSL",
                "latitude": 53.55108,
                "longitude": 9.99368,
                "postcode": "20095",
                "max_power_kw": 250.0,
            }
        ]
    )

    with pytest.raises(KeyError, match="missing required column"):
        match_bnetza(sites, pd.DataFrame({"ladestation_id": [1]}))

    # Non-numeric register IDs warn and skip Stage 1, falling back to Stage 2;
    # ArtLadeeinrichtung fallback matches HPC when LadeleistungInKW is NaN.
    register = _make_register_df(
        [
            {
                "ladestation_id": "EXT-001",
                "ladepunkt_id": "EXT-001-0#CCS",
                "BetreiberBereinigt": "Tesla Germany GmbH",
                "Breitengrad": 53.55108,
                "Laengengrad": 9.99368,
                "PLZ": "20095",
                "LadeleistungInKW": float("nan"),
                "ArtLadeeinrichtung": "Schnellladeeinrichtung",
            }
        ]
    )
    with caplog.at_level(logging.WARNING, logger="etl.afir.sites"):
        out = match_bnetza(sites, register)

    assert "do not match numeric format" in caplog.text
    assert out.loc[0, "match_method"] == "coords"
    assert out.loc[0, "bnetza_ladestation_id"] == "EXT-001"
    assert pd.isna(out.loc[0, "bnetza_ladepunkt_id"])
