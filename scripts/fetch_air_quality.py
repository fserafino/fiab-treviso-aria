#!/usr/bin/env python3
"""Raccolta dati qualità dell'aria per Treviso e Castelfranco Veneto.

Aggrega tre fonti:
1. Centralina ufficiale ARPAV REST v1 (dati orari PM102 e PM2.52 -> medie giornaliere + serie oraria).
2. Previsioni ARPAV / SPIAIR CAMx KML (24/48/72h PM10 min-max, matching geometrico point-in-polygon).
3. Sensori civici Sensor.Community / Luftdaten (archivio CSV giornaliero PM10 e PM2.5,
   con supporto multi-sensore, auto-discovery su bounding box e tolleranza a sensori intermittenti).

Salva in modo incrementale, atomico e idempotente su docs/data/air_quality.json.
"""

from __future__ import annotations

import argparse
import base64
import csv
import gzip
import json
import logging
import os
import re
import socket
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

try:
    from zoneinfo import ZoneInfo

    ROME_TZ = ZoneInfo("Europe/Rome")
except Exception:  # pragma: no cover - fallback se tzdata non presente
    ROME_TZ = timezone(timedelta(hours=1))

LOGGER = logging.getLogger("fetch_air_quality")

ARPAV_REST_URL = "https://api.arpa.veneto.it/REST/v1/aria_valori_orari?codseqst=500000021"
CAMX_KML_URLS = (
    ("24", "https://www.arpa.veneto.it/api/risorse/data-aria/Forecast/CAMx_4_PM10avrg_24.kml"),
    ("48", "https://www.arpa.veneto.it/api/risorse/data-aria/Forecast/CAMx_4_PM10avrg_48.kml"),
    ("72", "https://www.arpa.veneto.it/api/risorse/data-aria/Forecast/CAMx_4_PM10avrg_72.kml"),
)

SENSOR_COMMUNITY_BOX_TEMPLATE = (
    "https://data.sensor.community/airrohr/v1/filter/box={lat_min},{lon_min},{lat_max},{lon_max}"
)
SENSOR_COMMUNITY_ARCHIVE_TEMPLATE = (
    "https://archive.sensor.community/{date}/{date}_{sensor_type}_sensor_{sensor_id}.csv"
)


@dataclass(frozen=True)
class CityConfig:
    """Configurazione di una città monitorata."""

    key: str
    name: str
    camx_point: tuple[float, float]  # (lat, lon)
    arpav_station_id: str | None = None
    arpav_station_label: str | None = None
    arpav_rest_url: str | None = None
    sensor_community_bbox: tuple[float, float, float, float] | None = None
    seed_sensors: tuple[tuple[str, str], ...] = ()


CITIES: tuple[CityConfig, ...] = (
    CityConfig(
        key="treviso",
        name="Treviso",
        # Centralina ARPAV di via Lancieri di Novara (45.67172° N, 12.23781° E)
        camx_point=(45.67172, 12.23781),
        arpav_station_id="500000021",
        arpav_station_label="TV Via Lancieri (500000021)",
        arpav_rest_url=ARPAV_REST_URL,
        sensor_community_bbox=(45.63, 12.19, 45.70, 12.28),
        seed_sensors=(("53070", "sds011"),),
    ),
    CityConfig(
        key="castelfranco",
        name="Castelfranco Veneto",
        # Centro di Castelfranco Veneto
        camx_point=(45.67000, 11.92720),
        arpav_station_id=None,
        arpav_station_label=None,
        arpav_rest_url=None,
        sensor_community_bbox=(45.64, 11.88, 45.71, 11.99),
        seed_sensors=(),
    ),
)

KML_NS = "http://www.opengis.net/kml/2.2"
MAX_HOURLY_ITEMS = 72
DEFAULT_OUTPUT_PATH = Path(__file__).resolve().parent.parent / "docs" / "data" / "air_quality.json"

DEFAULT_TIMEOUTS = (10, 15)
DEFAULT_RETRY_DELAYS = (2,)
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}


def rome_now() -> datetime:
    """Restituisce data e ora correnti nel fuso orario Europe/Rome."""
    return datetime.now(ROME_TZ)


def _append_query_param(url: str, key: str, value: str) -> str:
    """Aggiunge o aggiorna un parametro query su un URL."""
    parts = urlparse(url)
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != key]
    params.append((key, value))
    return urlunparse(parts._replace(query=urlencode(params)))


def _redact_url(url: str) -> str:
    """Nasconde i parametri query (es. token segreti) nei log."""
    parts = urlparse(url)
    if parts.query:
        return urlunparse(parts._replace(query="..."))
    return url


def _decode_bridge_entry(entry: Any, expect_json: bool = False) -> Any:
    """Estrae i dati da una voce del payload restituito dal ponte Apps Script."""
    if not isinstance(entry, dict) or not entry.get("ok"):
        err = entry.get("error") if isinstance(entry, dict) else "voce mancante"
        raise RuntimeError(f"Errore bridge ARPAV: {err}")
    data = entry.get("data")
    if entry.get("encoding") == "gzip_base64":
        if not isinstance(data, str):
            raise RuntimeError("Payload gzip_base64 non valido")
        text = gzip.decompress(base64.b64decode(data)).decode("utf-8", errors="replace")
        return json.loads(text) if expect_json else text
    if expect_json and isinstance(data, str):
        return json.loads(data)
    return data


def fetch_bridge_payload(bridge_url: str) -> dict[str, Any]:
    """Interroga il ponte Google Apps Script (modalità compatta gzip_base64)."""
    url = _append_query_param(bridge_url, "compact", "1")
    raw = fetch_text(url, timeouts=(25, 40), retry_delays=(3,))
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise RuntimeError("Risposta JSON del ponte non valida")
    if payload.get("ok") is False:
        raise RuntimeError(str(payload.get("error") or "Errore bridge non autorizzato"))
    return payload


def _decode_response_bytes(raw_bytes: bytes, content_encoding: str = "") -> str:
    """Decodifica il corpo HTTP gestendo gzip, deflate e UTF-8."""
    encoding = content_encoding.lower()
    if "gzip" in encoding or raw_bytes[:2] == b"\x1f\x8b":
        raw_bytes = gzip.decompress(raw_bytes)
    elif "deflate" in encoding:
        raw_bytes = zlib.decompress(raw_bytes)
    return raw_bytes.decode("utf-8", errors="replace")


def fetch_text(
    url: str,
    timeout: int | None = None,
    timeouts: tuple[int, ...] = DEFAULT_TIMEOUTS,
    retry_delays: tuple[int, ...] = DEFAULT_RETRY_DELAYS,
) -> str:
    """Scarica il contenuto testuale UTF-8 di un URL con retry e supporto gzip."""
    effective_timeouts = (timeout,) if timeout is not None else timeouts
    headers = {
        "User-Agent": "FIAB-Aria-Dashboard/1.0 (+https://github.com)",
        "Accept": "application/json, application/xml, text/csv, */*",
        "Accept-Encoding": "gzip, deflate",
        "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
        "Connection": "close",
    }

    last_exc: Exception | None = None
    total_attempts = len(effective_timeouts)

    for idx, cur_timeout in enumerate(effective_timeouts):
        started = time.monotonic()
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=cur_timeout) as resp:
                raw_bytes = resp.read()
                content_encoding = resp.headers.get("Content-Encoding", "") if resp.headers else ""
                return _decode_response_bytes(raw_bytes, content_encoding)
        except urllib.error.HTTPError as exc:
            elapsed = time.monotonic() - started
            last_exc = exc
            if exc.code not in RETRYABLE_HTTP_CODES or idx == total_attempts - 1:
                raise
            LOGGER.warning(
                "Tentativo %d/%d fallito per %s (HTTP %d dopo %.1fs)",
                idx + 1,
                total_attempts,
                _redact_url(url),
                exc.code,
                elapsed,
            )
        except (TimeoutError, socket.timeout, urllib.error.URLError, OSError) as exc:
            elapsed = time.monotonic() - started
            last_exc = exc
            if idx == total_attempts - 1:
                raise
            LOGGER.warning(
                "Tentativo %d/%d fallito per %s dopo %.1fs: %s",
                idx + 1,
                total_attempts,
                _redact_url(url),
                elapsed,
                exc,
            )

        delay = retry_delays[min(idx, len(retry_delays) - 1)] if retry_delays else 0
        if delay > 0:
            time.sleep(delay)

    assert last_exc is not None  # pragma: no cover
    raise last_exc


def _normalize_sensor_list(sensors: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Normalizza e deduplica una lista di sensori {id, type}."""
    seen: dict[str, dict[str, str]] = {}
    for sensor in sensors:
        if not isinstance(sensor, dict):
            continue
        sid = str(sensor.get("id") or "").strip()
        stype = str(sensor.get("type") or "sds011").strip().lower()
        if not sid or not stype:
            continue
        seen[sid] = {"id": sid, "type": stype}
    return [seen[k] for k in sorted(seen, key=lambda x: (len(x), x))]


def empty_dataset(cities: tuple[CityConfig, ...] = CITIES) -> dict[str, Any]:
    """Crea la struttura JSON iniziale del dataset a partire da CITIES."""
    cities_dict: dict[str, Any] = {}
    for city in cities:
        seed = [{"id": sid, "type": stype} for sid, stype in city.seed_sensors]
        cities_dict[city.key] = {
            "name": city.name,
            "arpav_station": city.arpav_station_label,
            "known_sensors": _normalize_sensor_list(seed),
            "daily": {},
            "hourly": [],
        }

    return {
        "meta": {
            "updated_at": None,
            "last_attempt_at": None,
            "source_updated_at": {
                "arpav_rest": None,
                "camx": None,
                "sensor_community": None,
            },
            "thresholds": {"pm10": 50, "pm25": 25},
            "min_valid_hours": 18,
            "sources": {
                "arpav_rest": ARPAV_REST_URL,
                "camx_kml": "https://www.arpa.veneto.it/api/risorse/data-aria/Forecast/CAMx_4_PM10avrg_{24,48,72}.kml",
                "sensor_community": "https://archive.sensor.community/ (auto-discovery + ID noti)",
            },
        },
        "cities": cities_dict,
    }


def load_dataset(path: Path, cities: tuple[CityConfig, ...] = CITIES) -> dict[str, Any]:
    """Carica il dataset esistente o ne inizializza uno vuoto."""
    base = empty_dataset(cities)
    if not path.exists():
        return base
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)

    existing_meta = data.get("meta", {})
    for key in ("updated_at", "last_attempt_at", "thresholds", "min_valid_hours"):
        if key in existing_meta:
            base["meta"][key] = existing_meta[key]
    if isinstance(existing_meta.get("source_updated_at"), dict):
        base["meta"]["source_updated_at"].update(existing_meta["source_updated_at"])

    for city in cities:
        existing_city = data.get("cities", {}).get(city.key, {})
        base["cities"][city.key]["daily"] = existing_city.get("daily", {})
        base["cities"][city.key]["hourly"] = existing_city.get("hourly", [])
        merged_sensors = base["cities"][city.key]["known_sensors"] + existing_city.get(
            "known_sensors", []
        )
        legacy_sid = existing_city.get("sensor_community_id")
        if legacy_sid:
            merged_sensors.append({"id": str(legacy_sid), "type": "sds011"})
        base["cities"][city.key]["known_sensors"] = _normalize_sensor_list(merged_sensors)
    return base


def parse_camx_description(desc: str) -> tuple[float, float] | None:
    """Estrae (min, max) dalla descrizione testuale di un poligono CAMx."""
    if not desc:
        return None
    cleaned = re.sub(r"(?:ug|µg)\s*/\s*m\s*3\b", "", desc, flags=re.IGNORECASE)
    nums = [float(n.replace(",", ".")) for n in re.findall(r"\d+(?:[.,]\d+)?", cleaned)]
    if len(nums) >= 2:
        return nums[0], nums[1]
    if len(nums) == 1:
        lower = cleaned.lower()
        if "<" in lower or "inferiore" in lower or "fino" in lower:
            return 0.0, nums[0]
        return nums[0], nums[0]
    return None


def _parse_kml_ring(coords_text: str) -> list[tuple[float, float]]:
    """Converte il testo KML <coordinates> in una lista di punti (lon, lat)."""
    ring: list[tuple[float, float]] = []
    for token in coords_text.strip().split():
        parts = token.split(",")
        if len(parts) < 2:
            continue
        try:
            lon = float(parts[0])
            lat = float(parts[1])
        except ValueError:
            continue
        ring.append((lon, lat))
    return ring


def point_in_polygon(lon: float, lat: float, ring: list[tuple[float, float]]) -> bool:
    """Verifica con ray-casting se il punto (lon, lat) cade dentro il poligono KML."""
    if len(ring) < 3:
        return False
    lons = [p[0] for p in ring]
    lats = [p[1] for p in ring]
    if lon < min(lons) or lon > max(lons) or lat < min(lats) or lat > max(lats):
        return False

    inside = False
    j = len(ring) - 1
    for i, (xi, yi) in enumerate(ring):
        xj, yj = ring[j]
        if (yi > lat) != (yj > lat):
            x_intersect = (xj - xi) * (lat - yi) / (yj - yi) + xi
            if lon < x_intersect:
                inside = not inside
        j = i
    return inside


def _find_child_text(element: ET.Element, tag: str) -> str:
    """Legge il testo di un sotto-elemento KML tollerando namespace KML o assente."""
    for candidate in (f"{{{KML_NS}}}{tag}", tag):
        child = element.find(candidate)
        if child is not None and child.text:
            return child.text.strip()
    return ""


def parse_camx_kml(
    kml_text: str,
    cities: tuple[CityConfig, ...] = CITIES,
) -> dict[str, dict[str, dict[str, float]]]:
    """Estrae le previsioni PM10 min/max per le città configurate tramite point-in-polygon."""
    root = ET.fromstring(kml_text)
    results: dict[str, dict[str, dict[str, float]]] = {}

    documents = root.findall(f"{{{KML_NS}}}Document")
    if not documents:
        documents = root.findall("Document")

    for doc in documents:
        raw_id = (doc.attrib.get("id") or "").strip()
        if not re.fullmatch(r"\d{8}", raw_id):
            continue
        date_iso = f"{raw_id[:4]}-{raw_id[4:6]}-{raw_id[6:8]}"

        city_mins: dict[str, list[float]] = defaultdict(list)
        city_maxs: dict[str, list[float]] = defaultdict(list)

        for pm in doc.findall(f".//{{{KML_NS}}}Placemark") + doc.findall(".//Placemark"):
            coords_el = pm.find(f".//{{{KML_NS}}}coordinates")
            if coords_el is None:
                coords_el = pm.find(".//coordinates")
            coords = coords_el.text if coords_el is not None and coords_el.text else ""
            if not coords:
                continue

            ring = _parse_kml_ring(coords)
            matched_cities = [
                city for city in cities if point_in_polygon(city.camx_point[1], city.camx_point[0], ring)
            ]
            if not matched_cities:
                continue

            desc = _find_child_text(pm, "description")
            parsed = parse_camx_description(desc)
            if parsed is None:
                continue
            vmin, vmax = parsed
            for city in matched_cities:
                city_mins[city.key].append(vmin)
                city_maxs[city.key].append(vmax)

        day_res: dict[str, dict[str, float]] = {}
        for city in cities:
            mins = city_mins.get(city.key)
            maxs = city_maxs.get(city.key)
            if mins and maxs:
                day_res[city.key] = {
                    "min": round(sum(mins) / len(mins), 2),
                    "max": round(sum(maxs) / len(maxs), 2),
                }
        if day_res:
            results[date_iso] = day_res

    return results


def parse_arpav_rest_hourly(
    payload: dict[str, Any] | list[dict[str, Any]],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Elabora i dati orari ARPAV REST v1 (PM102, PM2.52)."""
    rows = payload.get("data", []) if isinstance(payload, dict) else payload
    if not isinstance(rows, list):
        return {}, []

    hourly_by_ts: dict[str, dict[str, Any]] = {}
    daily_buckets: dict[str, dict[str, list[float]]] = defaultdict(
        lambda: {"pm10": [], "pm25": []}
    )

    param_map = {
        "PM102": "pm10",
        "PM2.52": "pm25",
    }

    for row in rows:
        if not isinstance(row, dict):
            continue
        param_raw = str(row.get("PARAMETRO") or "").strip()
        metric = param_map.get(param_raw)
        if metric is None:
            continue

        raw_val = row.get("MEDIA")
        if raw_val is None or raw_val == "":
            continue
        try:
            val = float(raw_val)
        except (TypeError, ValueError):
            continue
        if val < 0 or val > 2000:
            continue

        ts_raw = str(row.get("DATA") or "").strip()
        try:
            dt = datetime.fromisoformat(ts_raw)
        except ValueError:
            continue
        ts_norm = dt.replace(tzinfo=None).isoformat(timespec="seconds")
        date_iso = ts_norm[:10]

        entry = hourly_by_ts.setdefault(ts_norm, {"timestamp": ts_norm})
        entry[metric] = round(val, 2)
        daily_buckets[date_iso][metric].append(val)

    daily_map: dict[str, dict[str, Any]] = {}
    for date_iso, metrics in sorted(daily_buckets.items()):
        day_entry: dict[str, Any] = {}
        if metrics["pm10"]:
            day_entry["pm10"] = round(sum(metrics["pm10"]) / len(metrics["pm10"]), 2)
            day_entry["pm10_hours"] = len(metrics["pm10"])
        if metrics["pm25"]:
            day_entry["pm25"] = round(sum(metrics["pm25"]) / len(metrics["pm25"]), 2)
            day_entry["pm25_hours"] = len(metrics["pm25"])
        if day_entry:
            daily_map[date_iso] = day_entry

    hourly_list = [hourly_by_ts[ts] for ts in sorted(hourly_by_ts)]
    return daily_map, hourly_list


def parse_sensor_community_box(items: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Individua i sensori PM (P1/P2) attivi da una risposta API filter/box."""
    if not isinstance(items, list):
        return []
    discovered: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        values = item.get("sensordatavalues") or []
        has_pm = any(
            isinstance(v, dict) and v.get("value_type") in ("P1", "P2")
            for v in values
        )
        if not has_pm:
            continue
        sensor = item.get("sensor") or {}
        sid = sensor.get("id")
        stype = (sensor.get("sensor_type") or {}).get("name") or "sds011"
        if sid is not None:
            discovered.append({"id": str(sid), "type": str(stype).lower()})
    return _normalize_sensor_list(discovered)


def parse_sensor_community_csv(csv_text: str) -> dict[str, Any] | None:
    """Calcola le medie giornaliere PM10 (P1) e PM2.5 (P2) dal CSV Sensor.Community."""
    lines = [line for line in csv_text.splitlines() if line.strip()]
    if len(lines) < 2:
        return None

    reader = csv.DictReader(lines, delimiter=";")
    p1_vals: list[float] = []
    p2_vals: list[float] = []

    for row in reader:
        for key, target in (("P1", p1_vals), ("P2", p2_vals)):
            raw = (row.get(key) or "").strip()
            if not raw:
                continue
            try:
                val = float(raw)
            except ValueError:
                continue
            if 0 <= val < 1000:
                target.append(val)

    if not p1_vals and not p2_vals:
        return None

    result: dict[str, Any] = {"samples": max(len(p1_vals), len(p2_vals))}
    if p1_vals:
        result["pm10"] = round(sum(p1_vals) / len(p1_vals), 2)
    if p2_vals:
        result["pm25"] = round(sum(p2_vals) / len(p2_vals), 2)
    return result


def aggregate_sensor_community_results(
    per_sensor: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any] | None:
    """Aggrega i risultati di uno o più sensori attivi nello stesso giorno."""
    if not per_sensor:
        return None

    pm10_vals = [res["pm10"] for _, res in per_sensor if "pm10" in res]
    pm25_vals = [res["pm25"] for _, res in per_sensor if "pm25" in res]
    total_samples = sum(int(res.get("samples", 0)) for _, res in per_sensor)
    sensor_ids = [sid for sid, _ in per_sensor]

    aggregated: dict[str, Any] = {
        "samples": total_samples,
        "active_sensors": len(per_sensor),
        "sensor_ids": sensor_ids,
    }
    if pm10_vals:
        aggregated["pm10"] = round(sum(pm10_vals) / len(pm10_vals), 2)
    if pm25_vals:
        aggregated["pm25"] = round(sum(pm25_vals) / len(pm25_vals), 2)
    return aggregated


def merge_hourly_series(
    existing: list[dict[str, Any]],
    incoming: list[dict[str, Any]],
    max_items: int = MAX_HOURLY_ITEMS,
) -> list[dict[str, Any]]:
    """Unisce le serie orarie per timestamp mantenendo gli ultimi max_items record."""
    merged: dict[str, dict[str, Any]] = {}
    for item in existing:
        ts = item.get("timestamp")
        if ts:
            merged[ts] = dict(item)
    for item in incoming:
        ts = item.get("timestamp")
        if ts:
            cur = merged.get(ts, {"timestamp": ts})
            cur.update(item)
            merged[ts] = cur
    ordered = [merged[ts] for ts in sorted(merged)]
    return ordered[-max_items:]


def sort_daily_dict(daily: dict[str, Any]) -> dict[str, Any]:
    """Ordina cronologicamente le chiavi YYYY-MM-DD."""
    return {k: daily[k] for k in sorted(daily)}


def save_dataset_atomic(output_path: Path, dataset: dict[str, Any]) -> None:
    """Salva il JSON su file temporaneo e sostituisce atomicamente la destinazione."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            json.dump(dataset, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, output_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def collect_camx(
    dataset: dict[str, Any],
    cities: tuple[CityConfig, ...],
    bridge_payload: dict[str, Any] | None,
) -> tuple[bool, tuple[str, str, str]]:
    """Raccoglie e aggiorna le previsioni CAMx per tutte le città configurate."""
    camx_ok_count = 0
    camx_errors: list[str] = []
    camx_bridge = bridge_payload.get("camx", {}) if isinstance(bridge_payload, dict) else {}

    for horizon, url in CAMX_KML_URLS:
        name = url.rsplit("/", 1)[-1]
        try:
            if horizon in camx_bridge:
                kml_text = _decode_bridge_entry(camx_bridge[horizon], expect_json=False)
            else:
                kml_text = fetch_text(url)
            forecasts = parse_camx_kml(kml_text, cities=cities)
            for date_iso, city_forecasts in forecasts.items():
                for city_key, fc_vals in city_forecasts.items():
                    day_slot = dataset["cities"][city_key]["daily"].setdefault(date_iso, {})
                    day_slot["forecast"] = fc_vals
            camx_ok_count += 1
            LOGGER.info("CAMx %s: elaborate %d date", name, len(forecasts))
        except Exception as exc:
            camx_errors.append(f"{name}: {exc}")
            LOGGER.warning("Errore CAMx %s: %s", url, exc)

    row = (
        "ARPAV CAMx KML",
        "OK" if not camx_errors else ("Parziale" if camx_ok_count > 0 else "Errore"),
        f"{camx_ok_count}/{len(CAMX_KML_URLS)} file elaborati"
        + (f" ({'; '.join(camx_errors)})" if camx_errors else ""),
    )
    return camx_ok_count > 0, row


def collect_arpav(
    dataset: dict[str, Any],
    cities: tuple[CityConfig, ...],
    bridge_payload: dict[str, Any] | None,
) -> tuple[bool, str | None, tuple[str, str, str]]:
    """Raccoglie e aggiorna i dati orari/giornalieri ARPAV REST per le città con centralina."""
    arpav_cities = [c for c in cities if c.arpav_rest_url]
    if not arpav_cities:
        return True, None, ("ARPAV REST", "Saltato", "Nessuna stazione configurata")

    all_ok = True
    last_error: str | None = None
    details: list[str] = []

    for city in arpav_cities:
        try:
            if isinstance(bridge_payload, dict) and "arpav_rest" in bridge_payload and city.key == "treviso":
                payload = _decode_bridge_entry(bridge_payload["arpav_rest"], expect_json=True)
            else:
                raw_json = fetch_text(city.arpav_rest_url)  # type: ignore[arg-type]
                payload = json.loads(raw_json)

            daily_map, hourly_list = parse_arpav_rest_hourly(payload)
            city_obj = dataset["cities"][city.key]
            for date_iso, arpav_vals in daily_map.items():
                day_slot = city_obj["daily"].setdefault(date_iso, {})
                day_slot["arpav"] = arpav_vals
            city_obj["hourly"] = merge_hourly_series(city_obj["hourly"], hourly_list)

            if not hourly_list:
                all_ok = False
            latest_ts = hourly_list[-1]["timestamp"] if hourly_list else "nessuno"
            details.append(f"{city.name}: {len(daily_map)}g, {len(hourly_list)}h (ultima: {latest_ts})")
            LOGGER.info(
                "ARPAV REST (%s): aggiornati %d giorni e %d record orari",
                city.key,
                len(daily_map),
                len(hourly_list),
            )
        except Exception as exc:
            all_ok = False
            last_error = str(exc)
            details.append(f"{city.name}: ERRORE ({last_error})")
            LOGGER.error("Errore ARPAV REST (%s): %s", city.key, exc)

    state_label = "OK" if all_ok else ("ERRORE" if last_error else "Vuoto")
    return all_ok, last_error, ("ARPAV REST", state_label, "; ".join(details))


def collect_sensor_community(
    dataset: dict[str, Any],
    cities: tuple[CityConfig, ...],
    current_time: datetime,
) -> tuple[bool, list[tuple[str, str, str]]]:
    """Esegue auto-discovery e raccolta CSV Sensor.Community per le città configurate."""
    rows: list[tuple[str, str, str]] = []
    any_updated = False

    for city in cities:
        if city.sensor_community_bbox is None:
            continue
        city_obj = dataset["cities"][city.key]
        lat_min, lon_min, lat_max, lon_max = city.sensor_community_bbox
        box_url = SENSOR_COMMUNITY_BOX_TEMPLATE.format(
            lat_min=lat_min,
            lon_min=lon_min,
            lat_max=lat_max,
            lon_max=lon_max,
        )
        try:
            box_items = json.loads(fetch_text(box_url))
            discovered = parse_sensor_community_box(box_items)
            if discovered:
                city_obj["known_sensors"] = _normalize_sensor_list(
                    city_obj["known_sensors"] + discovered
                )
                LOGGER.info(
                    "Sensor.Community %s: sensori noti aggiornati (%d)",
                    city.key,
                    len(city_obj["known_sensors"]),
                )
        except Exception as exc:
            LOGGER.warning("Errore auto-discovery Sensor.Community %s: %s", city.key, exc)

        sensors = city_obj.get("known_sensors", [])
        if not sensors:
            LOGGER.info("Sensor.Community %s: nessun sensore noto o attivo al momento", city.key)
            rows.append((f"Sensor.Community ({city.key})", "Nessun sensore", "0 sensori attivi/noti"))
            continue

        city_daily = city_obj["daily"]
        updated_days = 0
        for days_ago in (1, 2, 3):
            target_date = (current_time - timedelta(days=days_ago)).strftime("%Y-%m-%d")
            per_sensor: list[tuple[str, dict[str, Any]]] = []
            for sensor in sensors:
                sid = sensor["id"]
                stype = sensor["type"]
                arch_url = SENSOR_COMMUNITY_ARCHIVE_TEMPLATE.format(
                    date=target_date,
                    sensor_type=stype,
                    sensor_id=sid,
                )
                try:
                    csv_text = fetch_text(arch_url)
                    sc_vals = parse_sensor_community_csv(csv_text)
                    if sc_vals is not None:
                        per_sensor.append((sid, sc_vals))
                except urllib.error.HTTPError as exc:
                    if exc.code == 404:
                        LOGGER.info(
                            "Sensor.Community %s (%s) offline o archivio non disponibile per %s",
                            sid,
                            city.key,
                            target_date,
                        )
                    else:
                        LOGGER.warning(
                            "Errore HTTP Sensor.Community %s (%s) %s: %s",
                            sid,
                            city.key,
                            target_date,
                            exc,
                        )
                except Exception as exc:
                    LOGGER.warning(
                        "Errore Sensor.Community %s (%s) %s: %s",
                        sid,
                        city.key,
                        target_date,
                        exc,
                    )

            aggregated = aggregate_sensor_community_results(per_sensor)
            if aggregated is not None:
                city_daily.setdefault(target_date, {})["sensor_community"] = aggregated
                updated_days += 1
                any_updated = True
                LOGGER.info("Sensor.Community %s %s: %s", city.key, target_date, aggregated)

        rows.append(
            (
                f"Sensor.Community ({city.key})",
                "OK",
                f"{len(sensors)} sensori noti, {updated_days} giorni aggiornati",
            )
        )

    return any_updated, rows


def write_github_step_summary(rows: list[tuple[str, str, str]], updated_at: str | None) -> None:
    """Scrive una tabella di stato leggibile in GitHub Actions Step Summary."""
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    lines = [
        "### Stato raccolta dati qualità aria",
        "",
        f"Ultimo tentativo: `{updated_at or '—'}`",
        "",
        "| Fonte | Esito | Dettaglio |",
        "| :--- | :--- | :--- |",
    ]
    for source, state_label, detail in rows:
        safe_detail = detail.replace("|", "/").replace("\n", " ")
        lines.append(f"| {source} | {state_label} | {safe_detail} |")
    lines.append("")
    with Path(summary_path).open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def update_all_with_status(
    output_path: Path,
    now: datetime | None = None,
    arpav_bridge_url: str | None = None,
    cities: tuple[CityConfig, ...] = CITIES,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Coordina l'aggiornamento da tutte le fonti e salva atomicamente il dataset."""
    current_time = now or rome_now()
    attempt_iso = current_time.isoformat(timespec="seconds")
    dataset = load_dataset(output_path, cities=cities)
    summary_rows: list[tuple[str, str, str]] = []

    bridge_url = (
        arpav_bridge_url
        if arpav_bridge_url is not None
        else os.environ.get("ARPAV_BRIDGE_URL", "")
    ).strip()
    bridge_payload: dict[str, Any] | None = None
    if bridge_url:
        try:
            bridge_payload = fetch_bridge_payload(bridge_url)
            LOGGER.info("Bridge Apps Script ARPAV interrogato con successo (%s)", bridge_payload.get("fetched_at"))
        except Exception as exc:
            LOGGER.warning("Errore interrogazione bridge Apps Script (provo diretto): %s", exc)
            summary_rows.append(("Bridge Apps Script", "ERRORE", str(exc)))

    camx_ok, camx_row = collect_camx(dataset, cities, bridge_payload)
    summary_rows.append(camx_row)

    arpav_ok, arpav_error, arpav_row = collect_arpav(dataset, cities, bridge_payload)
    summary_rows.append(arpav_row)

    sc_updated, sc_rows = collect_sensor_community(dataset, cities, current_time)
    summary_rows.extend(sc_rows)

    for city in cities:
        dataset["cities"][city.key]["daily"] = sort_daily_dict(
            dataset["cities"][city.key]["daily"]
        )

    dataset["meta"]["last_attempt_at"] = attempt_iso
    source_ts = dataset["meta"]["source_updated_at"]
    if camx_ok:
        source_ts["camx"] = attempt_iso
    if arpav_ok:
        source_ts["arpav_rest"] = attempt_iso
    if sc_updated:
        source_ts["sensor_community"] = attempt_iso
    if arpav_ok or camx_ok or sc_updated:
        dataset["meta"]["updated_at"] = attempt_iso

    save_dataset_atomic(output_path, dataset)

    status = {
        "arpav_ok": arpav_ok,
        "arpav_error": arpav_error,
        "attempt_at": attempt_iso,
        "summary_rows": summary_rows,
    }
    return dataset, status


def update_all(
    output_path: Path,
    now: datetime | None = None,
    arpav_bridge_url: str | None = None,
    cities: tuple[CityConfig, ...] = CITIES,
) -> dict[str, Any]:
    """Esegue la raccolta da tutte le fonti e aggiorna il file JSON."""
    dataset, _ = update_all_with_status(
        output_path,
        now=now,
        arpav_bridge_url=arpav_bridge_url,
        cities=cities,
    )
    return dataset


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    parser = argparse.ArgumentParser(description="Aggiorna i dati qualità aria per il cruscotto FIAB.")
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help="Percorso file JSON di destinazione",
    )
    parser.add_argument(
        "--arpav-bridge-url",
        default=None,
        help="URL Web App Google Apps Script da usare come ponte per ARPAV REST e CAMx",
    )
    parser.add_argument(
        "--fail-on-arpav-error",
        action="store_true",
        help="Esce con codice 1 se la fonte ARPAV REST fallisce (dopo aver salvato le altre fonti)",
    )
    args = parser.parse_args()
    _, status = update_all_with_status(
        args.output,
        arpav_bridge_url=args.arpav_bridge_url,
    )
    write_github_step_summary(status["summary_rows"], status["attempt_at"])
    if args.fail_on_arpav_error and not status["arpav_ok"]:
        LOGGER.error("Esecuzione fallita: ARPAV REST non disponibile (%s)", status["arpav_error"])
        sys.exit(1)


if __name__ == "__main__":
    main()
