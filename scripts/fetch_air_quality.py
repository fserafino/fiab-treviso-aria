#!/usr/bin/env python3
"""Raccolta dati qualità dell'aria per Treviso e Castelfranco Veneto.

Aggrega tre fonti:
1. Centralina ufficiale ARPAV REST v1 (dati orari PM102 e PM2.52 -> medie giornaliere + serie oraria).
2. Previsioni ARPAV / SPIAIR CAMx KML (24/48/72h PM10 min-max).
3. Sensori civici Sensor.Community / Luftdaten (archivio CSV giornaliero PM10 e PM2.5,
   con supporto multi-sensore, auto-discovery su bounding box e tolleranza a sensori intermittenti).

Salva in modo incrementale e idempotente su docs/data/air_quality.json.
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
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from collections import defaultdict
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
CAMX_KML_URLS = [
    "https://www.arpa.veneto.it/api/risorse/data-aria/Forecast/CAMx_4_PM10avrg_24.kml",
    "https://www.arpa.veneto.it/api/risorse/data-aria/Forecast/CAMx_4_PM10avrg_48.kml",
    "https://www.arpa.veneto.it/api/risorse/data-aria/Forecast/CAMx_4_PM10avrg_72.kml",
]

SENSOR_COMMUNITY_CONFIG: dict[str, dict[str, Any]] = {
    "treviso": {
        "seed_sensors": [{"id": "53070", "type": "sds011"}],
        "bbox": (45.63, 12.19, 45.70, 12.28),
    },
    "castelfranco": {
        # Eventuali ID noti possono essere aggiunti qui (es. {"id": "12345", "type": "sds011"});
        # l'auto-discovery via bbox individua comunque i sensori PM appena risultano attivi.
        "seed_sensors": [],
        "bbox": (45.64, 11.88, 45.71, 11.99),
    },
}

SENSOR_COMMUNITY_BOX_TEMPLATE = (
    "https://data.sensor.community/airrohr/v1/filter/box={lat_min},{lon_min},{lat_max},{lon_max}"
)
SENSOR_COMMUNITY_ARCHIVE_TEMPLATE = (
    "https://archive.sensor.community/{date}/{date}_{sensor_type}_sensor_{sensor_id}.csv"
)

CASTELFRANCO_COORDS_MARKER = "11.9499504912504,45.6757033101612"
TREVISO_COORDS_MARKER = (
    "12.2063576330066,45.6687882510308 12.2084141484201,45.704735123971"
)

KML_NS = "http://www.opengis.net/kml/2.2"
MAX_HOURLY_ITEMS = 72
DEFAULT_OUTPUT_PATH = Path(__file__).resolve().parent.parent / "docs" / "data" / "air_quality.json"


def rome_now() -> datetime:
    """Restituisce data e ora correnti nel fuso orario Europe/Rome."""
    return datetime.now(ROME_TZ)


DEFAULT_TIMEOUTS = (10, 15)
DEFAULT_RETRY_DELAYS = (2,)
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}


def _append_query_param(url: str, key: str, value: str) -> str:
    """Aggiunge o aggiorna un parametro query su un URL."""
    parts = urlparse(url)
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != key]
    params.append((key, value))
    return urlunparse(parts._replace(query=urlencode(params)))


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


def _redact_url(url: str) -> str:
    """Nasconde i parametri query (es. token segreti) nei log."""
    parts = urlparse(url)
    if parts.query:
        return urlunparse(parts._replace(query="..."))
    return url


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


def empty_dataset() -> dict[str, Any]:
    """Crea la struttura JSON iniziale del dataset."""
    return {
        "meta": {
            "updated_at": None,
            "thresholds": {"pm10": 50, "pm25": 25},
            "min_valid_hours": 18,
            "sources": {
                "arpav_rest": ARPAV_REST_URL,
                "camx_kml": "https://www.arpa.veneto.it/api/risorse/data-aria/Forecast/CAMx_4_PM10avrg_{24,48,72}.kml",
                "sensor_community": "https://archive.sensor.community/ (auto-discovery + ID noti per Treviso e Castelfranco)",
            },
        },
        "cities": {
            "treviso": {
                "name": "Treviso",
                "arpav_station": "TV Via Lancieri (500000021)",
                "known_sensors": _normalize_sensor_list(
                    SENSOR_COMMUNITY_CONFIG["treviso"]["seed_sensors"]
                ),
                "daily": {},
                "hourly": [],
            },
            "castelfranco": {
                "name": "Castelfranco Veneto",
                "arpav_station": None,
                "known_sensors": _normalize_sensor_list(
                    SENSOR_COMMUNITY_CONFIG["castelfranco"]["seed_sensors"]
                ),
                "daily": {},
                "hourly": [],
            },
        },
    }


def load_dataset(path: Path) -> dict[str, Any]:
    """Carica il dataset esistente o ne inizializza uno vuoto."""
    if not path.exists():
        return empty_dataset()
    with path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)
    base = empty_dataset()
    base["meta"].update({k: v for k, v in data.get("meta", {}).items() if k != "sources"})
    for city_key in ("treviso", "castelfranco"):
        existing_city = data.get("cities", {}).get(city_key, {})
        base["cities"][city_key]["daily"] = existing_city.get("daily", {})
        base["cities"][city_key]["hourly"] = existing_city.get("hourly", [])
        merged_sensors = base["cities"][city_key]["known_sensors"] + existing_city.get(
            "known_sensors", []
        )
        # Compatibilità con eventuale vecchio campo singolo sensor_community_id
        legacy_sid = existing_city.get("sensor_community_id")
        if legacy_sid:
            merged_sensors.append({"id": str(legacy_sid), "type": "sds011"})
        base["cities"][city_key]["known_sensors"] = _normalize_sensor_list(merged_sensors)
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


def _find_child_text(element: ET.Element, tag: str) -> str:
    """Legge il testo di un sotto-elemento KML tollerando namespace KML o assente."""
    for candidate in (f"{{{KML_NS}}}{tag}", tag):
        child = element.find(candidate)
        if child is not None and child.text:
            return child.text.strip()
    return ""


def parse_camx_kml(kml_text: str) -> dict[str, dict[str, dict[str, float]]]:
    """Estrae le previsioni PM10 min/max per Treviso e Castelfranco da un file KML."""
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

        cf_mins: list[float] = []
        cf_maxs: list[float] = []
        tv_mins: list[float] = []
        tv_maxs: list[float] = []

        for pm in doc.findall(f".//{{{KML_NS}}}Placemark") + doc.findall(".//Placemark"):
            coords_el = pm.find(f".//{{{KML_NS}}}coordinates")
            if coords_el is None:
                coords_el = pm.find(".//coordinates")
            coords = coords_el.text if coords_el is not None and coords_el.text else ""
            if not coords:
                continue

            is_cf = CASTELFRANCO_COORDS_MARKER in coords
            is_tv = TREVISO_COORDS_MARKER in coords
            if not is_cf and not is_tv:
                continue

            desc = _find_child_text(pm, "description")
            parsed = parse_camx_description(desc)
            if parsed is None:
                continue
            vmin, vmax = parsed
            if is_cf:
                cf_mins.append(vmin)
                cf_maxs.append(vmax)
            if is_tv:
                tv_mins.append(vmin)
                tv_maxs.append(vmax)

        day_res: dict[str, dict[str, float]] = {}
        if cf_mins:
            day_res["castelfranco"] = {
                "min": round(sum(cf_mins) / len(cf_mins), 2),
                "max": round(sum(cf_maxs) / len(cf_maxs), 2),
            }
        if tv_mins:
            day_res["treviso"] = {
                "min": round(sum(tv_mins) / len(tv_mins), 2),
                "max": round(sum(tv_maxs) / len(tv_maxs), 2),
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
        if len(ts_raw) < 13 or not re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}", ts_raw):
            continue
        ts_norm = ts_raw[:19] if len(ts_raw) >= 19 else f"{ts_raw[:13]}:00:00"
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
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Esegue la raccolta da tutte le fonti, aggiorna il JSON e restituisce lo stato."""
    current_time = now or rome_now()
    dataset = load_dataset(output_path)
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

    # 1. Previsioni ARPAV CAMx (24, 48, 72h)
    camx_ok = 0
    camx_errors: list[str] = []
    camx_bridge = bridge_payload.get("camx", {}) if isinstance(bridge_payload, dict) else {}
    for horizon, url in zip(("24", "48", "72"), CAMX_KML_URLS):
        name = url.rsplit("/", 1)[-1]
        try:
            if horizon in camx_bridge:
                kml_text = _decode_bridge_entry(camx_bridge[horizon], expect_json=False)
            else:
                kml_text = fetch_text(url)
            forecasts = parse_camx_kml(kml_text)
            for date_iso, city_forecasts in forecasts.items():
                for city_key, fc_vals in city_forecasts.items():
                    day_slot = dataset["cities"][city_key]["daily"].setdefault(date_iso, {})
                    day_slot["forecast"] = fc_vals
            camx_ok += 1
            LOGGER.info("CAMx %s: elaborate %d date", name, len(forecasts))
        except Exception as exc:
            camx_errors.append(f"{name}: {exc}")
            LOGGER.warning("Errore CAMx %s: %s", url, exc)
    summary_rows.append(
        (
            "ARPAV CAMx KML",
            "OK" if not camx_errors else ("Parziale" if camx_ok > 0 else "Errore"),
            f"{camx_ok}/{len(CAMX_KML_URLS)} file elaborati"
            + (f" ({'; '.join(camx_errors)})" if camx_errors else ""),
        )
    )

    # 2. Centralina ufficiale ARPAV REST v1 (Treviso 500000021)
    arpav_ok = False
    arpav_error: str | None = None
    try:
        if isinstance(bridge_payload, dict) and "arpav_rest" in bridge_payload:
            payload = _decode_bridge_entry(bridge_payload["arpav_rest"], expect_json=True)
        else:
            raw_json = fetch_text(ARPAV_REST_URL)
            payload = json.loads(raw_json)
        daily_map, hourly_list = parse_arpav_rest_hourly(payload)
        tv_city = dataset["cities"]["treviso"]
        for date_iso, arpav_vals in daily_map.items():
            day_slot = tv_city["daily"].setdefault(date_iso, {})
            day_slot["arpav"] = arpav_vals
        tv_city["hourly"] = merge_hourly_series(tv_city["hourly"], hourly_list)
        arpav_ok = len(hourly_list) > 0
        latest_ts = hourly_list[-1]["timestamp"] if hourly_list else "nessuno"
        summary_rows.append(
            (
                "ARPAV REST (Treviso)",
                "OK" if arpav_ok else "Vuoto",
                f"{len(daily_map)} giorni, {len(hourly_list)} ore (ultima: {latest_ts})",
            )
        )
        LOGGER.info(
            "ARPAV REST: aggiornati %d giorni e %d record orari",
            len(daily_map),
            len(hourly_list),
        )
    except Exception as exc:
        arpav_error = str(exc)
        summary_rows.append(("ARPAV REST (Treviso)", "ERRORE", arpav_error))
        LOGGER.error("Errore ARPAV REST: %s", exc)

    # 3. Sensor.Community: auto-discovery su bbox + archivi CSV tolleranti a sensori offline
    for city_key, cfg in SENSOR_COMMUNITY_CONFIG.items():
        city_obj = dataset["cities"][city_key]
        lat_min, lon_min, lat_max, lon_max = cfg["bbox"]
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
                    city_key,
                    len(city_obj["known_sensors"]),
                )
        except Exception as exc:
            LOGGER.warning("Errore auto-discovery Sensor.Community %s: %s", city_key, exc)

        sensors = city_obj.get("known_sensors", [])
        if not sensors:
            LOGGER.info("Sensor.Community %s: nessun sensore noto o attivo al momento", city_key)
            summary_rows.append((f"Sensor.Community ({city_key})", "Nessun sensore", "0 sensori attivi/noti"))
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
                            city_key,
                            target_date,
                        )
                    else:
                        LOGGER.warning(
                            "Errore HTTP Sensor.Community %s (%s) %s: %s",
                            sid,
                            city_key,
                            target_date,
                            exc,
                        )
                except Exception as exc:
                    LOGGER.warning(
                        "Errore Sensor.Community %s (%s) %s: %s",
                        sid,
                        city_key,
                        target_date,
                        exc,
                    )

            aggregated = aggregate_sensor_community_results(per_sensor)
            if aggregated is not None:
                city_daily.setdefault(target_date, {})["sensor_community"] = aggregated
                updated_days += 1
                LOGGER.info("Sensor.Community %s %s: %s", city_key, target_date, aggregated)

        summary_rows.append(
            (
                f"Sensor.Community ({city_key})",
                "OK",
                f"{len(sensors)} sensori noti, {updated_days} giorni aggiornati",
            )
        )

    for city_key in ("treviso", "castelfranco"):
        dataset["cities"][city_key]["daily"] = sort_daily_dict(
            dataset["cities"][city_key]["daily"]
        )

    dataset["meta"]["updated_at"] = current_time.isoformat(timespec="seconds")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8") as fh:
        json.dump(dataset, fh, ensure_ascii=False, indent=2)
        fh.write("\n")

    status = {
        "arpav_ok": arpav_ok,
        "arpav_error": arpav_error,
        "summary_rows": summary_rows,
    }
    return dataset, status


def update_all(
    output_path: Path,
    now: datetime | None = None,
    arpav_bridge_url: str | None = None,
) -> dict[str, Any]:
    """Esegue la raccolta da tutte le fonti e aggiorna il file JSON."""
    dataset, _ = update_all_with_status(
        output_path,
        now=now,
        arpav_bridge_url=arpav_bridge_url,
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
    dataset, status = update_all_with_status(
        args.output,
        arpav_bridge_url=args.arpav_bridge_url,
    )
    write_github_step_summary(status["summary_rows"], dataset["meta"].get("updated_at"))
    if args.fail_on_arpav_error and not status["arpav_ok"]:
        LOGGER.error("Esecuzione fallita: ARPAV REST non disponibile (%s)", status["arpav_error"])
        sys.exit(1)


if __name__ == "__main__":
    main()
