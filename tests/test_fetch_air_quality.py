"""Test unitari per scripts/fetch_air_quality.py (libreria standard unittest)."""

from __future__ import annotations

import base64
import gzip
import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import fetch_air_quality as faq  # noqa: E402


SAMPLE_KML = """<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document id="20261220">
    <Folder>
      <Placemark>
        <name>Concentrazione PM10:</name>
        <description xmlns:kml="http://www.opengis.net/kml/2.2" xmlns="">tra 20 e 30 ug/m3</description>
        <Polygon><outerBoundaryIs><LinearRing>
          <coordinates>11.890,45.640 11.890,45.680 11.950,45.680 11.950,45.640 11.890,45.640</coordinates>
        </LinearRing></outerBoundaryIs></Polygon>
      </Placemark>
      <Placemark>
        <name>Concentrazione PM10:</name>
        <description xmlns="">tra 40 e 50 ug/m3</description>
        <Polygon><outerBoundaryIs><LinearRing>
          <coordinates>11.750,45.380 11.750,45.420 11.820,45.420 11.820,45.380 11.750,45.380</coordinates>
        </LinearRing></outerBoundaryIs></Polygon>
      </Placemark>
      <Placemark>
        <name>Concentrazione PM10:</name>
        <description xmlns="">tra 10 e 20 ug/m3</description>
        <Polygon><outerBoundaryIs><LinearRing>
          <coordinates>12.2063576330066,45.6687882510308 12.2084141484201,45.704735123971 12.2597168979502,45.703281357447 12.2576276395018,45.6673362957659 12.2063576330066,45.6687882510308</coordinates>
        </LinearRing></outerBoundaryIs></Polygon>
      </Placemark>
    </Folder>
  </Document>
</kml>
"""

EMPTY_KML = """<?xml version="1.0" encoding="UTF-8"?>
<kml xmlns="http://www.opengis.net/kml/2.2">
  <Document id="20261222">
    <Folder><name>griglia_CAMx_4</name></Folder>
  </Document>
</kml>
"""


class TestFetchAirQuality(unittest.TestCase):
    def test_parse_camx_description_variants(self) -> None:
        self.assertEqual(faq.parse_camx_description("tra 20 e 30 ug/m3"), (20.0, 30.0))
        self.assertEqual(faq.parse_camx_description("tra 0 e 3 ug/m3"), (0.0, 3.0))
        self.assertEqual(faq.parse_camx_description("oltre 50 ug/m3"), (50.0, 50.0))
        self.assertEqual(faq.parse_camx_description("< 10 µg/m3"), (0.0, 10.0))
        self.assertIsNone(faq.parse_camx_description(""))

    def test_parse_camx_kml_valid_and_empty(self) -> None:
        parsed = faq.parse_camx_kml(SAMPLE_KML)
        self.assertIn("2026-12-20", parsed)
        self.assertEqual(parsed["2026-12-20"]["castelfranco"], {"min": 20.0, "max": 30.0})
        self.assertEqual(parsed["2026-12-20"]["treviso"], {"min": 10.0, "max": 20.0})
        self.assertEqual(faq.parse_camx_kml(EMPTY_KML), {})

    def test_point_in_polygon(self) -> None:
        square = [(12.20, 45.66), (12.20, 45.70), (12.25, 45.70), (12.25, 45.66), (12.20, 45.66)]
        # Centralina Via Lancieri
        self.assertTrue(faq.point_in_polygon(12.23781, 45.67172, square))
        # Punto esterno
        self.assertFalse(faq.point_in_polygon(11.92720, 45.67000, square))
        self.assertFalse(faq.point_in_polygon(12.23, 45.67, [(12.0, 45.0), (12.1, 45.1)]))

    def test_parse_arpav_rest_hourly(self) -> None:
        payload = {
            "success": True,
            "data": [
                {"DATA": "2026-12-19T23:00:00", "PARAMETRO": "PM102", "MEDIA": 40.0},
                {"DATA": "2026-12-19T23:00:00", "PARAMETRO": "PM2.52", "MEDIA": 30.0},
                {"DATA": "2026-12-19T22:00:00", "PARAMETRO": "PM102", "MEDIA": 20.0},
                {"DATA": "2026-12-19T21:00:00", "PARAMETRO": "PM102", "MEDIA": None},
                {"DATA": "2026-12-19T20:00:00", "PARAMETRO": "PM102", "MEDIA": -5},
                {"DATA": "2026-12-20T05:00:00", "PARAMETRO": "PM102", "MEDIA": 0},
                {"DATA": "2026-12-20T05:00:00", "PARAMETRO": "O3", "MEDIA": 44.0},
            ],
        }
        daily, hourly = faq.parse_arpav_rest_hourly(payload)
        self.assertEqual(
            daily["2026-12-19"],
            {"pm10": 30.0, "pm10_hours": 2, "pm25": 30.0, "pm25_hours": 1},
        )
        self.assertEqual(daily["2026-12-20"], {"pm10": 0.0, "pm10_hours": 1})
        self.assertEqual(len(hourly), 3)
        self.assertEqual(hourly[-1], {"timestamp": "2026-12-20T05:00:00", "pm10": 0.0})

    def test_parse_sensor_community_box_and_csv(self) -> None:
        box_items = [
            {
                "sensor": {"id": 90001, "sensor_type": {"name": "SDS011"}},
                "sensordatavalues": [{"value_type": "P1"}, {"value_type": "P2"}],
            },
            {
                "sensor": {"id": 90002, "sensor_type": {"name": "DHT22"}},
                "sensordatavalues": [{"value_type": "temperature"}],
            },
        ]
        self.assertEqual(
            faq.parse_sensor_community_box(box_items),
            [{"id": "90001", "type": "sds011"}],
        )

        csv_text = (
            "sensor_id;sensor_type;location;lat;lon;timestamp;P1;durP1;ratioP1;P2;durP2;ratioP2\n"
            "53070;SDS011;38954;45.66;12.22;2026-12-19T00:01:00;40.0;;;20.0;;\n"
            "53070;SDS011;38954;45.66;12.22;2026-12-19T00:04:00;50.0;;;30.0;;\n"
            "53070;SDS011;38954;45.66;12.22;2026-12-19T00:07:00;;;;;;\n"
        )
        self.assertEqual(
            faq.parse_sensor_community_csv(csv_text),
            {"samples": 2, "pm10": 45.0, "pm25": 25.0},
        )
        self.assertIsNone(faq.parse_sensor_community_csv("sensor_id;P1;P2\n"))

    def test_aggregate_multi_sensor_results(self) -> None:
        self.assertIsNone(faq.aggregate_sensor_community_results([]))
        agg = faq.aggregate_sensor_community_results(
            [
                ("90001", {"samples": 100, "pm10": 30.0, "pm25": 20.0}),
                ("90002", {"samples": 200, "pm10": 40.0, "pm25": 26.0}),
            ]
        )
        self.assertEqual(
            agg,
            {
                "samples": 300,
                "active_sensors": 2,
                "sensor_ids": ["90001", "90002"],
                "pm10": 35.0,
                "pm25": 23.0,
            },
        )

    def test_merge_hourly_series_cap_and_dedup(self) -> None:
        existing = [
            {"timestamp": "2026-12-19T01:00:00", "pm10": 10},
            {"timestamp": "2026-12-19T02:00:00", "pm10": 12},
        ]
        incoming = [
            {"timestamp": "2026-12-19T02:00:00", "pm10": 15, "pm25": 9},
            {"timestamp": "2026-12-19T03:00:00", "pm10": 18},
        ]
        merged = faq.merge_hourly_series(existing, incoming, max_items=2)
        self.assertEqual(
            merged,
            [
                {"timestamp": "2026-12-19T02:00:00", "pm10": 15, "pm25": 9},
                {"timestamp": "2026-12-19T03:00:00", "pm10": 18},
            ],
        )

    def test_update_all_intermittent_castelfranco_sensors(self) -> None:
        arpav_payload = json.dumps(
            {
                "data": [
                    {"DATA": "2026-12-19T12:00:00", "PARAMETRO": "PM102", "MEDIA": 32.5},
                    {"DATA": "2026-12-19T12:00:00", "PARAMETRO": "PM2.52", "MEDIA": 21.0},
                ]
            }
        )
        sc_csv_tv = (
            "sensor_id;sensor_type;location;lat;lon;timestamp;P1;durP1;ratioP1;P2;durP2;ratioP2\n"
            "53070;SDS011;38954;45.66;12.22;2026-12-19T12:00:00;36.0;;;24.0;;\n"
        )
        sc_csv_cf1 = (
            "sensor_id;sensor_type;location;lat;lon;timestamp;P1;durP1;ratioP1;P2;durP2;ratioP2\n"
            "91111;SDS011;99991;45.67;11.92;2026-12-19T12:00:00;28.0;;;18.0;;\n"
        )
        cf_box = json.dumps(
            [
                {
                    "sensor": {"id": 91111, "sensor_type": {"name": "SDS011"}},
                    "sensordatavalues": [{"value_type": "P1"}, {"value_type": "P2"}],
                },
                {
                    "sensor": {"id": 92222, "sensor_type": {"name": "SDS011"}},
                    "sensordatavalues": [{"value_type": "P1"}, {"value_type": "P2"}],
                },
            ]
        )

        def fake_fetch(url: str, timeout: int = 25) -> str:
            if "CAMx_4_PM10avrg_24" in url:
                return SAMPLE_KML
            if "CAMx_4_PM10avrg_48" in url:
                raise RuntimeError("Timeout simulato")
            if "CAMx_4_PM10avrg_72" in url:
                return EMPTY_KML
            if "aria_valori_orari" in url:
                return arpav_payload
            if "filter/box=45.64,11.88" in url:
                return cf_box
            if "filter/box=" in url:
                return "[]"
            if "2026-12-19_sds011_sensor_53070.csv" in url:
                return sc_csv_tv
            if "2026-12-19_sds011_sensor_91111.csv" in url:
                return sc_csv_cf1
            # 92222 è spento -> 404 gestito senza errori
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        fixed_now = datetime(2026, 12, 20, 8, 0, tzinfo=timezone(timedelta(hours=1)))
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "air_quality.json"
            with mock.patch.object(faq, "fetch_text", side_effect=fake_fetch):
                ds1 = faq.update_all(out_path, now=fixed_now)
                ds2 = faq.update_all(out_path, now=fixed_now)

            self.assertEqual(ds1["cities"]["treviso"]["daily"], ds2["cities"]["treviso"]["daily"])
            self.assertEqual(
                [s["id"] for s in ds1["cities"]["castelfranco"]["known_sensors"]],
                ["91111", "92222"],
            )
            self.assertEqual(
                ds1["cities"]["castelfranco"]["daily"]["2026-12-19"]["sensor_community"],
                {
                    "samples": 1,
                    "active_sensors": 1,
                    "sensor_ids": ["91111"],
                    "pm10": 28.0,
                    "pm25": 18.0,
                },
            )

    def test_fetch_text_retries_timeout_and_decodes_gzip(self) -> None:
        compressed = gzip.compress(b'{"ok":true}')

        class FakeResp:
            def __init__(self, payload: bytes, encoding: str = "") -> None:
                self._payload = payload
                self.headers = {"Content-Encoding": encoding} if encoding else {}

            def read(self) -> bytes:
                return self._payload

            def __enter__(self) -> "FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

        calls = {"count": 0}

        def fake_urlopen(req: object, timeout: int = 30) -> FakeResp:
            calls["count"] += 1
            if calls["count"] == 1:
                raise TimeoutError("timed out")
            return FakeResp(compressed, encoding="gzip")

        with (
            mock.patch.object(faq.urllib.request, "urlopen", side_effect=fake_urlopen),
            mock.patch.object(faq.time, "sleep") as sleep_mock,
        ):
            res = faq.fetch_text("https://example.org/test", timeouts=(10, 20), retry_delays=(1,))

        self.assertEqual(res, '{"ok":true}')
        self.assertEqual(calls["count"], 2)
        sleep_mock.assert_called_once_with(1)

    def test_fetch_text_does_not_retry_404(self) -> None:
        calls = {"count": 0}

        def fake_urlopen(req: object, timeout: int = 30) -> object:
            calls["count"] += 1
            raise urllib.error.HTTPError("https://example.org/404", 404, "Not Found", {}, None)

        with (
            mock.patch.object(faq.urllib.request, "urlopen", side_effect=fake_urlopen),
            mock.patch.object(faq.time, "sleep") as sleep_mock,
        ):
            with self.assertRaises(urllib.error.HTTPError):
                faq.fetch_text("https://example.org/404", timeouts=(10, 20), retry_delays=(1,))

        self.assertEqual(calls["count"], 1)
        sleep_mock.assert_not_called()

    def test_update_all_with_status_reports_arpav_failure(self) -> None:
        def fake_fetch(url: str, timeout: int = 25) -> str:
            if "CAMx_4_PM10avrg_24" in url:
                return SAMPLE_KML
            if "aria_valori_orari" in url:
                raise TimeoutError("timed out")
            if "filter/box=" in url:
                return "[]"
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        fixed_now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone(timedelta(hours=1)))
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "air_quality.json"
            with mock.patch.object(faq, "fetch_text", side_effect=fake_fetch):
                ds, status = faq.update_all_with_status(out_path, now=fixed_now)

            self.assertFalse(status["arpav_ok"])
            self.assertIn("timed out", status["arpav_error"])
            self.assertEqual(
                ds["cities"]["treviso"]["daily"]["2026-12-20"]["forecast"],
                {"min": 10.0, "max": 20.0},
            )

    def test_update_all_with_google_apps_script_bridge(self) -> None:
        arpav_obj = {
            "data": [
                {"DATA": "2026-12-21T10:00:00", "PARAMETRO": "PM102", "MEDIA": 11.0},
                {"DATA": "2026-12-21T00:00:00", "PARAMETRO": "PM2.52", "MEDIA": 10.3},
            ]
        }
        bridge_payload = {
            "fetched_at": "2026-12-21T11:40:00Z",
            "arpav_rest": {
                "ok": True,
                "encoding": "gzip_base64",
                "data": base64.b64encode(
                    gzip.compress(json.dumps(arpav_obj).encode("utf-8"))
                ).decode("ascii"),
            },
            "camx": {
                "24": {
                    "ok": True,
                    "encoding": "gzip_base64",
                    "data": base64.b64encode(
                        gzip.compress(SAMPLE_KML.encode("utf-8"))
                    ).decode("ascii"),
                },
                "48": {"ok": True, "data": EMPTY_KML},
                "72": {"ok": False, "error": "HTTP 503"},
            },
        }

        def fake_fetch(url: str, **kwargs: object) -> str:
            if "script.google.com" in url:
                self.assertIn("token=secret123", url)
                self.assertIn("compact=1", url)
                return json.dumps(bridge_payload)
            if "filter/box=" in url:
                return "[]"
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        fixed_now = datetime(2026, 12, 21, 12, 0, tzinfo=timezone(timedelta(hours=1)))
        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "air_quality.json"
            with mock.patch.object(faq, "fetch_text", side_effect=fake_fetch):
                ds, status = faq.update_all_with_status(
                    out_path,
                    now=fixed_now,
                    arpav_bridge_url="https://script.google.com/macros/s/demo/exec?token=secret123",
                )

            self.assertTrue(status["arpav_ok"])
            self.assertEqual(
                ds["cities"]["treviso"]["daily"]["2026-12-21"]["arpav"],
                {"pm10": 11.0, "pm10_hours": 1, "pm25": 10.3, "pm25_hours": 1},
            )
            self.assertEqual(
                ds["cities"]["treviso"]["daily"]["2026-12-20"]["forecast"],
                {"min": 10.0, "max": 20.0},
            )
            self.assertEqual(
                ds["cities"]["treviso"]["hourly"][-1],
                {"timestamp": "2026-12-21T10:00:00", "pm10": 11.0},
            )

    def test_fetch_bridge_payload_rejects_unauthorized(self) -> None:
        with mock.patch.object(
            faq,
            "fetch_text",
            return_value='{"ok": false, "error": "Unauthorized"}',
        ):
            with self.assertRaisesRegex(RuntimeError, "Unauthorized"):
                faq.fetch_bridge_payload("https://script.google.com/macros/s/demo/exec")

    def test_source_updated_at_and_atomic_save(self) -> None:
        arpav_ok_payload = json.dumps(
            {"data": [{"DATA": "2026-12-21T08:00:00", "PARAMETRO": "PM102", "MEDIA": 12.0}]}
        )
        t1 = datetime(2026, 12, 21, 9, 0, tzinfo=timezone(timedelta(hours=1)))
        t2 = datetime(2026, 12, 21, 15, 0, tzinfo=timezone(timedelta(hours=1)))

        def fetch_t1(url: str, **kwargs: object) -> str:
            if "CAMx_4_PM10avrg_24" in url:
                return SAMPLE_KML
            if "aria_valori_orari" in url:
                return arpav_ok_payload
            if "filter/box=" in url:
                return "[]"
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        def fetch_t2_arpav_down(url: str, **kwargs: object) -> str:
            if "CAMx_4_PM10avrg_24" in url:
                return SAMPLE_KML
            if "aria_valori_orari" in url:
                raise TimeoutError("timed out")
            if "filter/box=" in url:
                return "[]"
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)

        with tempfile.TemporaryDirectory() as tmp:
            out_path = Path(tmp) / "air_quality.json"
            with mock.patch.object(faq, "fetch_text", side_effect=fetch_t1):
                ds1, _ = faq.update_all_with_status(out_path, now=t1)
            with mock.patch.object(faq, "fetch_text", side_effect=fetch_t2_arpav_down):
                ds2, status2 = faq.update_all_with_status(out_path, now=t2)

            self.assertFalse(status2["arpav_ok"])
            self.assertEqual(ds2["meta"]["last_attempt_at"], t2.isoformat(timespec="seconds"))
            self.assertEqual(ds2["meta"]["source_updated_at"]["camx"], t2.isoformat(timespec="seconds"))
            # arpav_rest conserva il timestamp dell'ultimo aggiornamento riuscito (t1)
            self.assertEqual(
                ds2["meta"]["source_updated_at"]["arpav_rest"],
                ds1["meta"]["source_updated_at"]["arpav_rest"],
            )
            # Nessun file temporaneo residuo
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["air_quality.json"])


if __name__ == "__main__":
    unittest.main()
