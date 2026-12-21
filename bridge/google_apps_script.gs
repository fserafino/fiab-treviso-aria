/**
 * Ponte Google Apps Script per recuperare i feed ARPAV (REST v1 e KML CAMx)
 * aggirando il timeout dai runner cloud GitHub Actions.
 *
 * Istruzioni:
 * 1. Apri https://script.google.com -> Nuovo progetto -> incolla questo codice e salva.
 * 2. In alto seleziona "setupToken" e clicca "Esegui": genera e salva BRIDGE_TOKEN
 *    nelle Proprietà script (in alternativa impostalo manualmente in Impostazioni progetto).
 * 3. In alto seleziona "testBridge" e clicca "Esegui" per autorizzare le richieste HTTP
 *    esterne e verificare che arpav_rest e camx rispondano ok=true.
 * 4. Clicca "Distribuisci" -> "Nuova distribuzione" -> Tipo: "App web"
 *    - Esegui come: "Me"
 *    - Chi può accedere: "Chiunque"
 * 5. Copia l'URL ".../exec", aggiungi "?token=<IL_TUO_BRIDGE_TOKEN>" alla fine,
 *    e salvalo su GitHub in:
 *    Settings -> Secrets and variables -> Actions -> Secrets -> ARPAV_BRIDGE_URL
 */

var ARPAV_REST_URL =
  "https://api.arpa.veneto.it/REST/v1/aria_valori_orari?codseqst=500000021";

var CAMX_URLS = {
  "24": "https://www.arpa.veneto.it/api/risorse/data-aria/Forecast/CAMx_4_PM10avrg_24.kml",
  "48": "https://www.arpa.veneto.it/api/risorse/data-aria/Forecast/CAMx_4_PM10avrg_48.kml",
  "72": "https://www.arpa.veneto.it/api/risorse/data-aria/Forecast/CAMx_4_PM10avrg_72.kml"
};

function fetchSafe_(url, parseJson, compact) {
  try {
    var resp = UrlFetchApp.fetch(url, {
      muteHttpExceptions: true,
      followRedirects: true,
      headers: {
        "User-Agent": "FIAB-Aria-Bridge/1.0",
        "Accept": "application/json, application/xml, text/plain, */*"
      }
    });
    var code = resp.getResponseCode();
    if (code < 200 || code >= 300) {
      return { ok: false, status: code, error: "HTTP " + code };
    }
    var text = resp.getContentText("UTF-8");
    if (compact) {
      var gz = Utilities.gzip(Utilities.newBlob(text, "text/plain", "payload.txt"));
      return {
        ok: true,
        status: code,
        encoding: "gzip_base64",
        data: Utilities.base64Encode(gz.getBytes())
      };
    }
    return {
      ok: true,
      status: code,
      data: parseJson ? JSON.parse(text) : text
    };
  } catch (err) {
    return { ok: false, error: String(err) };
  }
}

function buildPayload_(compact) {
  return {
    fetched_at: new Date().toISOString(),
    arpav_rest: fetchSafe_(ARPAV_REST_URL, true, compact),
    camx: {
      "24": fetchSafe_(CAMX_URLS["24"], false, compact),
      "48": fetchSafe_(CAMX_URLS["48"], false, compact),
      "72": fetchSafe_(CAMX_URLS["72"], false, compact)
    }
  };
}

function jsonResponse_(obj) {
  return ContentService
    .createTextOutput(JSON.stringify(obj))
    .setMimeType(ContentService.MimeType.JSON);
}

function doGet(e) {
  var expectedToken = PropertiesService.getScriptProperties().getProperty("BRIDGE_TOKEN");
  if (!expectedToken) {
    return jsonResponse_({ ok: false, error: "BRIDGE_TOKEN not configured" });
  }
  var providedToken = e && e.parameter && e.parameter.token ? String(e.parameter.token) : "";
  if (providedToken !== expectedToken) {
    return jsonResponse_({ ok: false, error: "Unauthorized" });
  }

  var compact = Boolean(e && e.parameter && e.parameter.compact === "1");
  return jsonResponse_(buildPayload_(compact));
}

function setupToken() {
  var props = PropertiesService.getScriptProperties();
  var token = props.getProperty("BRIDGE_TOKEN");
  if (!token) {
    token = Utilities.getUuid().replace(/-/g, "");
    props.setProperty("BRIDGE_TOKEN", token);
  }
  Logger.log("BRIDGE_TOKEN: %s", token);
}

function testBridge() {
  var payload = buildPayload_(false);
  var arpavRows =
    payload.arpav_rest.ok && payload.arpav_rest.data && payload.arpav_rest.data.data
      ? payload.arpav_rest.data.data.length
      : 0;
  Logger.log("arpav_rest ok=%s rows=%s error=%s", payload.arpav_rest.ok, arpavRows, payload.arpav_rest.error || "");
  ["24", "48", "72"].forEach(function (h) {
    var item = payload.camx[h];
    Logger.log("camx %s ok=%s len=%s error=%s", h, item.ok, item.data ? item.data.length : 0, item.error || "");
  });
}
