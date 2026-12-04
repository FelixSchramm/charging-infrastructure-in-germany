"""Consistency checks for the synthetic AFIR fixtures (see fixtures/README.md).

The fixtures are the basis of all parser and aggregation tests. These tests make
sure they stay valid JSON, stay documented and really contain the scenarios the
README promises.
"""

import gzip
import json
import re
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
BERLIN = ZoneInfo("Europe/Berlin")
JSON_FILES = sorted(FIXTURES.rglob("*.json"))
GZ_FILES = sorted(FIXTURES.rglob("*.json.gz"))


def load(rel):
    """Load and parse a JSON fixture file.

    :param rel: path relative to the fixtures directory
    :return: parsed JSON object
    """
    return json.loads((FIXTURES / rel).read_text(encoding="utf-8"))


def static_points(doc):
    """Yield ``(site, station, charge_point)`` of a static publication.

    :param doc: parsed static DATEX II publication
    :return: iterator of ``(site, station, point)`` dicts
    """
    publication = doc["payload"]["aegiEnergyInfrastructureTablePublication"]
    for site in publication["energyInfrastructureTable"][0]["energyInfrastructureSite"]:
        for station in site["energyInfrastructureStation"]:
            for point in station["refillPoint"]:
                yield site, station, point["aegiElectricChargingPoint"]


def status_entries(doc):
    """Yield the status object of every charge point in a dynamic package.

    :param doc: parsed dynamic DATEX II document (with or without
        ``messageContainer``)
    :return: iterator of charge point status dicts
    """
    payload = (
        doc["messageContainer"]["payload"][0]
        if "messageContainer" in doc
        else doc["payload"]
    )
    publication = payload["aegiEnergyInfrastructureStatusPublication"]
    for site in publication["energyInfrastructureSiteStatus"]:
        for station in site["energyInfrastructureStationStatus"]:
            for wrapper in station["refillPointStatus"]:
                (body,) = wrapper.values()
                yield body


def protocol(doc):
    """Return ``codedExchangeProtocol`` from a dynamic package.

    :param doc: parsed dynamic DATEX II message container
    :return: exchange protocol string
    """
    context = doc["messageContainer"]["exchangeInformation"]["exchangeContext"]
    return context["codedExchangeProtocol"]["value"]


def publication_time(doc):
    """Return ``publicationTime`` from a dynamic package.

    :param doc: parsed dynamic DATEX II message container
    :return: ISO-8601 timestamp string
    """
    payload = doc["messageContainer"]["payload"][0]
    return payload["aegiEnergyInfrastructureStatusPublication"]["publicationTime"]


def station_id_types(station):
    """Map external identifier types to identifier values for a station.

    :param station: station dict from a static publication
    :return: dict mapping ``extendedValueG`` to ``identifier``
    """
    return {
        e["typeOfIdentifier"]["extendedValueG"]: e["identifier"]
        for e in station.get("externalIdentifier", [])
    }


@pytest.mark.parametrize("path", JSON_FILES, ids=lambda p: p.name)
def test_json_files_are_valid(path):
    """Verify every JSON fixture parses to a non-empty structure.

    :param path: path to a JSON fixture file
    :return: None
    """
    assert json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", GZ_FILES, ids=lambda p: p.name)
def test_gzip_variant_equals_plain_file(path):
    """Verify each gzip fixture decompresses identically to its plain JSON file.

    :param path: path to a ``.json.gz`` fixture file
    :return: None
    """
    plain = path.with_suffix("")
    assert gzip.decompress(path.read_bytes()) == plain.read_bytes()


def test_readme_describes_every_fixture_file():
    """Verify ``fixtures/README.md`` documents every JSON and gzip fixture file.

    :return: None
    """
    readme = (FIXTURES / "README.md").read_text(encoding="utf-8")
    for path in JSON_FILES + GZ_FILES:
        rel = path.relative_to(FIXTURES).as_posix()
        assert f"`{rel}`" in readme, rel


def test_stat_small_has_planned_gaps():
    """Verify ``stat_small.json`` counts, tariffs, and intentional gaps.

    :return: None
    """
    points = list(static_points(load("stat_small.json")))
    assert len(points) == 4
    assert len({site["idG"] for site, _, _ in points}) == 2
    assert len({station["idG"] for _, station, _ in points}) == 3
    no_evse = [p for _, _, p in points if "externalIdentifier" not in p]
    assert len(no_evse) == 1
    assert uuid.UUID(no_evse[0]["idG"])
    stations = {s["idG"]: s for _, s, _ in points}.values()
    no_coords = [
        s
        for s in stations
        if "coordinatesForDisplay" not in s["locationReference"]["locPointLocation"]
    ]
    assert len(no_coords) == 1
    assert all("stationIdBNetzA" in station_id_types(s) for s in stations)
    for _, _, point in points:
        rate = point["electricEnergy"][0]["energyRate"][0]
        assert rate["ratePolicy"]["value"] == "adHoc"
        assert rate["energyPrice"][0]["priceType"]["value"] == "pricePerKWh"


def test_dyn_snapshot_covers_all_static_points():
    """Verify ``dyn_snapshot.json`` covers all static points and price updates.

    :return: None
    """
    static_ids = [p["idG"] for _, _, p in static_points(load("stat_small.json"))]
    snapshot = load("dyn_snapshot.json")
    entries = list(status_entries(snapshot))
    assert protocol(snapshot) == "snapshotPull"
    assert [e["reference"]["idG"] for e in entries] == static_ids
    assert {e["status"]["value"] for e in entries} == {
        "available",
        "charging",
        "outOfOrder",
        "unknown",
    }
    rate_ids = {
        p["electricEnergy"][0]["energyRate"][0]["idG"]
        for _, _, p in static_points(load("stat_small.json"))
    }
    updates = [u for e in entries for u in e.get("energyRateUpdate", [])]
    assert len(updates) == 1
    assert updates[0]["energyRateReference"]["idG"] in rate_ids


def test_dyn_sequence_scenarios():
    """Verify all promised scenarios across ``dyn_sequence/`` snapshot and deltas.

    :return: None
    """
    names = sorted(p.name for p in (FIXTURES / "dyn_sequence").glob("*.json"))
    assert names[0] == "00_snapshot.json"
    assert len(names) == 6
    packages = [load(f"dyn_sequence/{n}") for n in names]
    assert packages[0] == load("dyn_snapshot.json")
    assert [protocol(p) for p in packages[1:]] == ["deltaPull"] * 5

    cp1, cp2, cp3, cp4 = [
        p["idG"] for _, _, p in static_points(load("stat_small.json"))
    ]
    history = {}  # idG -> [(time, status)], only real status changes
    for package in packages:
        for entry in status_entries(package):
            idg = entry["reference"]["idG"]
            assert idg in {cp1, cp2, cp3, cp4}
            when = datetime.fromisoformat(entry["lastUpdated"])
            status = entry["status"]["value"]
            changes = history.setdefault(idg, [])
            if not changes or changes[-1][1] != status:
                changes.append((when, status))

    # available -> charging -> available
    assert [s for _, s in history[cp1]] == ["available", "charging", "available"]
    # reserved is a real status, and a charging period under 30 s exists
    assert [s for _, s in history[cp4]] == [
        "unknown",
        "available",
        "charging",
        "available",
        "reserved",
    ]
    charging_start, charging_end = history[cp4][2][0], history[cp4][3][0]
    assert (charging_end - charging_start).total_seconds() < 30
    # price-only delta: the status of cp2 never changes after the snapshot
    assert [s for _, s in history[cp2]] == ["charging"]
    price_deltas = [
        p
        for p in packages[1:]
        if any("energyRateUpdate" in e for e in status_entries(p))
    ]
    assert len(price_deltas) == 1

    # deltas carry only changed charge points
    assert all(len(list(status_entries(p))) < 4 for p in packages[1:])
    # two deltas share one publicationTime
    times = [publication_time(p) for p in packages[1:]]
    assert len(times) - len(set(times)) == 1
    # one delta spans Berlin midnight although it is a single UTC day
    spans = []
    for package in packages[1:]:
        stamps = [
            datetime.fromisoformat(e["lastUpdated"]) for e in status_entries(package)
        ]
        spans.append(
            (
                len({s.astimezone(BERLIN).date() for s in stamps}),
                len({s.astimezone(ZoneInfo("UTC")).date() for s in stamps}),
            )
        )
    assert (2, 1) in spans


def test_tesla_like_variant():
    """Verify Tesla-like static and dynamic deviation fixtures.

    :return: None
    """
    doc = load("stat_tesla_like.json")
    points = list(static_points(doc))
    assert doc["payload"]["modelBaseVersionG"] == "3.6"
    for _, station, point in points:
        assert "externalIdentifier" not in point
        assert re.match(r"^[A-Z]{2}\*", point["idG"])
        assert "stationIdBNetzA" not in station_id_types(station)
        assert "electricEnergy" not in point
    rate = points[0][1]["electricEnergy"][0]["energyRate"][0]
    prices = rate["energyPrice"]
    assert len(prices) == 2 and all("overallPeriod" in p for p in prices)

    snapshot = load("dyn_tesla_like.json")
    entries = list(status_entries(snapshot))
    assert protocol(snapshot) == "snapshotPull"
    assert [e["reference"]["idG"] for e in entries] == [p["idG"] for _, _, p in points]
    statuses = {e["status"]["value"] for e in entries}
    assert "occupied" in statuses and "charging" not in statuses


def test_enbw_like_variant():
    """Verify EnBW-like static and dynamic deviation fixtures.

    :return: None
    """
    doc = load("stat_enbw_like.json")
    points = list(static_points(doc))
    station = points[0][1]
    assert re.fullmatch(r"\d+", station_id_types(station)["operatorIdBNetzA"])
    assert "stationIdBNetzA" not in station_id_types(station)
    rates = [
        r for _, _, p in points for e in p["electricEnergy"] for r in e["energyRate"]
    ]
    assert {r["idG"] for r in rates} == {"adHoc"}
    # the two-connector charge point carries two identical tariff entries
    assert len(points[0][2]["electricEnergy"]) == 2
    for rate in rates:
        kinds = {p["priceType"]["value"]: p for p in rate["energyPrice"]}
        assert all(
            p["taxIncluded"] is False and p["taxRate"] == 19 for p in kinds.values()
        )
        assert {"fromMinute", "toMinute"} <= set(
            kinds["pricePerMinute"]["timeBasedApplicability"]
        )

    delta = load("dyn_enbw_like.json")
    wrappers = [
        w
        for site in delta["messageContainer"]["payload"][0][
            "aegiEnergyInfrastructureStatusPublication"
        ]["energyInfrastructureSiteStatus"]
        for st in site["energyInfrastructureStationStatus"]
        for w in st["refillPointStatus"]
    ]
    assert all(list(w) == ["aegiRefillPointStatus"] for w in wrappers)
    assert protocol(delta) == "deltaPull"
    assert {e["reference"]["idG"] for e in status_entries(delta)} == {
        p["idG"] for _, _, p in points
    }


def test_gpjoule_like_variant():
    """Verify GP JOULE-like dynamic fixture without ``messageContainer``.

    :return: None
    """
    doc = load("dyn_gpjoule_like.json")
    assert "messageContainer" not in doc
    assert list(doc) == ["payload"]
    payload = doc["payload"]
    assert {
        "modelBaseVersionG",
        "profileNameG",
        "profileVersionG",
        "aegiEnergyInfrastructureStatusPublication",
    } <= set(payload)

    publication = payload["aegiEnergyInfrastructureStatusPublication"]
    sites = publication["energyInfrastructureSiteStatus"]
    assert len(sites) == 2
    wrappers = [
        w
        for site in sites
        for st in site["energyInfrastructureStationStatus"]
        for w in st["refillPointStatus"]
    ]
    assert all(list(w) == ["aegiElectricChargingPointStatus"] for w in wrappers)

    static_ids = [p["idG"] for _, _, p in static_points(load("stat_small.json"))]
    entries = list(status_entries(doc))
    assert len(entries) == 4
    assert [e["reference"]["idG"] for e in entries] == static_ids


def test_gls_like_variant():
    """Verify GLS-like static fixture with untyped, explicit, and invalid IDs.

    :return: None
    """
    doc = load("stat_gls_like.json")
    points = list(static_points(doc))
    assert len(points) == 5

    stations = {s["idG"]: s for _, s, _ in points}.values()
    assert all("externalIdentifier" not in s for s in stations)

    by_id = {p["idG"]: p for _, _, p in points}
    assert all(uuid.UUID(pid) for pid in by_id)

    untyped_no_star = by_id["d3000000-0000-4000-8000-000000000001"][
        "externalIdentifier"
    ][0]
    assert "typeOfIdentifier" not in untyped_no_star
    assert untyped_no_star["identifier"] == "DESYGE0000001"

    untyped_lower = by_id["d3000000-0000-4000-8000-000000000002"]["externalIdentifier"][
        0
    ]
    assert "typeOfIdentifier" not in untyped_lower
    assert untyped_lower["identifier"] == "de*syg*e0000002"

    explicit = by_id["d3000000-0000-4000-8000-000000000003"]["externalIdentifier"][0]
    assert explicit["typeOfIdentifier"]["extendedValueG"] == "evseId"

    invalid = by_id["d3000000-0000-4000-8000-000000000004"]["externalIdentifier"][0]
    assert "typeOfIdentifier" not in invalid
    assert invalid["identifier"] == "NOT-AN-EVSE-ID"

    other_type = by_id["d3000000-0000-4000-8000-000000000005"]["externalIdentifier"][0]
    assert other_type["typeOfIdentifier"]["extendedValueG"] == "stationIdBNetzA"


def test_eclearing_like_variant():
    """Verify e-clearing-like static fixture: net without taxRate and skipped types.

    :return: None
    """
    doc = load("stat_eclearing_like.json")
    points = list(static_points(doc))
    assert len(points) == 2

    prices = [
        price
        for _, _, point in points
        for energy in point["electricEnergy"]
        for rate in energy["energyRate"]
        for price in rate["energyPrice"]
    ]
    assert prices
    assert all(p["taxIncluded"] is False and "taxRate" not in p for p in prices)
    price_types = {p["priceType"]["value"] for p in prices}
    assert {"pricePerKWh", "pricePerMinute", "flatRate", "other", "parkingFee"} <= (
        price_types
    )
