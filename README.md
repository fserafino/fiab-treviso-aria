# Cruscotto Qualità dell'Aria · FIAB (Treviso e Castelfranco Veneto)

Cruscotto web statico e pipeline automatica (100% gratuiti su GitHub Pages + GitHub Actions) per confrontare i dati della qualità dell'aria provenienti da tre fonti:

1. **Centralina ufficiale ARPAV** (`TV Via Lancieri`, cod. `500000021`) via API REST v1 `aria_valori_orari` (`PM102` e `PM2.52`).
2. **Previsioni ARPAV / SPIAIR (CAMx)** via feed KML a 24, 48 e 72 ore (fascia min–max PM10) per Treviso e Castelfranco Veneto.
3. **Sensor.Community / Luftdaten** (sensore `SDS011 #53070` a Treviso + auto-discovery e supporto multi-sensore intermittente per i sensori nell'area di Castelfranco Veneto) via archivi CSV giornalieri (`P1` PM10 e `P2` PM2.5).

> **Nota sui sensori intermittenti di Castelfranco:** per Castelfranco Veneto non risultano centraline ARPAV locali; lo script effettua ad ogni run l'auto-discovery nell'area urbana (`SENSOR_COMMUNITY_CONFIG["castelfranco"]`) e gestisce senza errori eventuali giornate in cui uno o entrambi i sensori Sensor.Community sono spenti (calcolando la media solo sui sensori attivi). Se conosci già i due ID numerici esatti, puoi aggiungerli direttamente in `seed_sensors` dentro `scripts/fetch_air_quality.py`.

---

## Struttura del progetto

- `scripts/fetch_air_quality.py` — Script Python (solo libreria standard) che scarica le 3 fonti, aggrega i dati orari ARPAV in medie giornaliere (`>= 18/24` ore per giorno valido), conserva le ultime 72 ore e aggiorna `docs/data/air_quality.json`.
- `bridge/google_apps_script.gs` — Mini ponte Google Apps Script (`doGet`) per recuperare ARPAV REST e CAMx KML dai server Google evitando i timeout dai runner Azure di GitHub Actions.
- `tests/test_fetch_air_quality.py` — Test unitari `unittest`.
- `docs/` — Cruscotto statico (`index.html`, `styles.css`, `app.js`, `data/air_quality.json`) pronto per GitHub Pages.
- `.github/workflows/update-air-quality.yml` — Workflow schedulato **ogni 6 ore** per aggiornare automaticamente i dati.

---

## Pubblicazione gratuita su GitHub Pages

1. **Crea un repository pubblico su GitHub** (es. `fiab-aria-treviso`).
2. **Collega e carica questa cartella:**
   ```bash
   git init
   git branch -M main
   git add .
   git commit -m "Inizializza cruscotto qualità aria FIAB"
   git remote add origin https://github.com/<TUO-UTENTE>/<TUO-REPO>.git
   git push -u origin main
   ```
3. **Abilita GitHub Pages:**
   - Vai su **Settings → Pages**.
   - In **Build and deployment → Source** seleziona **Deploy from a branch**.
   - Seleziona branch **`main`** e cartella **`/docs`**, poi salva.
   - Dopo ~1 minuto il cruscotto sarà online su `https://<TUO-UTENTE>.github.io/<TUO-REPO>/`.
4. **Abilita il salvataggio automatico da GitHub Actions:**
   - Vai su **Settings → Actions → General → Workflow permissions**.
   - Seleziona **Read and write permissions** e salva.
5. **Configura il ponte Google Apps Script per ARPAV (necessario se i runner GitHub vanno in timeout verso ARPAV):**
   - Apri [script.google.com](https://script.google.com) → **Nuovo progetto** e incolla il contenuto di `bridge/google_apps_script.gs`, poi salva.
   - Seleziona in alto la funzione **`setupToken`** e clicca **Esegui**: genera automaticamente `BRIDGE_TOKEN` nelle *Proprietà script* e lo stampa nel log (copialo).
   - Seleziona in alto la funzione **`testBridge`** e clicca **Esegui** per autorizzare l'accesso HTTP esterno (verifica nel log che `arpav_rest ok=true` e `camx 24 ok=true`).
   - Clicca **Distribuisci → Nuova distribuzione → Tipo: App web** (`Esegui come: Me`, `Chi può accedere: Chiunque`) e copia l'URL finale `.../exec`.
   - Su GitHub vai su **Settings → Secrets and variables → Actions → New repository secret** (usa **Secrets**, non Variables), nome **`ARPAV_BRIDGE_URL`**, valore:
     `https://script.google.com/macros/s/<ID>/exec?token=<IL_TUO_BRIDGE_TOKEN>`
   - Vai nella scheda **Actions → Aggiorna dati qualità aria → Run workflow** per eseguire il primo aggiornamento completo.

---

## Incorporamento nel sito WordPress FIAB

Nella pagina WordPress desiderata, aggiungi un blocco **HTML personalizzato** e incolla:

```html
<iframe
  id="fiab-aria-iframe"
  src="https://<TUO-UTENTE>.github.io/<TUO-REPO>/"
  title="Cruscotto Qualità dell'Aria Treviso e Castelfranco - FIAB"
  style="width: 100%; min-height: 980px; border: 0; display: block;"
  loading="lazy"
></iframe>
<script>
  window.addEventListener("message", function (event) {
    if (event.data && event.data.type === "fiab-aria-resize" && event.data.height) {
      var frame = document.getElementById("fiab-aria-iframe");
      if (frame) {
        frame.style.height = (event.data.height + 16) + "px";
      }
    }
  });
</script>
```

---

## Esecuzione e test in locale

Con Python 3.10+:

```bash
python -m unittest discover -s tests -v
python scripts/fetch_air_quality.py
python -m http.server 8000 --directory docs
```

Poi apri `http://localhost:8000` nel browser.
