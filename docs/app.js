(function () {
  "use strict";

  const DATA_URL = "./data/air_quality.json";
  const DEFAULT_MIN_VALID_HOURS = 18;

  const state = {
    dataset: null,
    city: "treviso",
    range: "30",
    charts: {},
  };

  function formatDateIt(isoDate) {
    if (!isoDate || isoDate.length < 10) return isoDate || "—";
    const [y, m, d] = isoDate.slice(0, 10).split("-");
    return `${d}/${m}/${y}`;
  }

  function formatShortDate(isoDate) {
    if (!isoDate || isoDate.length < 10) return isoDate || "";
    const [, m, d] = isoDate.slice(0, 10).split("-");
    return `${d}/${m}`;
  }

  function formatHourLabel(ts) {
    if (!ts || ts.length < 16) return ts || "";
    const [, m, d] = ts.slice(0, 10).split("-");
    const hhmm = ts.slice(11, 16);
    return `${d}/${m} ${hhmm}`;
  }

  function formatFullHourDateTime(ts) {
    if (!ts || ts.length < 16) return ts || "—";
    const [y, m, d] = ts.slice(0, 10).split("-");
    const hhmm = ts.slice(11, 16);
    return `${d}/${m}/${y} ${hhmm}`;
  }

  function todayRomeIso() {
    try {
      return new Intl.DateTimeFormat("en-CA", { timeZone: "Europe/Rome" }).format(new Date());
    } catch {
      return new Date().toISOString().slice(0, 10);
    }
  }

  function addDaysIso(isoDate, deltaDays) {
    const [y, m, d] = isoDate.slice(0, 10).split("-").map(Number);
    const dt = new Date(Date.UTC(y, m - 1, d + deltaDays));
    return dt.toISOString().slice(0, 10);
  }

  function computeConsecutiveExceedances(cityData, todayIso, threshold, minHours) {
    if (!cityData.arpav_station) return null;
    const daily = cityData.daily || {};
    let streak = 0;
    let cursor = addDaysIso(todayIso, -1);
    while (true) {
      const rec = daily[cursor]?.arpav;
      if (!rec || rec.pm10 === undefined || (rec.pm10_hours || 0) < minHours) {
        break;
      }
      if (rec.pm10 > threshold) {
        streak += 1;
        cursor = addDaysIso(cursor, -1);
      } else {
        break;
      }
    }
    return streak;
  }

  function formatDateTimeIt(isoTs) {
    if (!isoTs) return "—";
    const dt = new Date(isoTs);
    if (Number.isNaN(dt.getTime())) return isoTs;
    return dt.toLocaleString("it-IT", {
      day: "2-digit",
      month: "2-digit",
      year: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function formatNum(val, decimals = 1) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "—";
    return Number(val).toFixed(decimals).replace(".", ",");
  }

  function postIframeHeight() {
    if (window.parent && window.parent !== window) {
      const height = document.documentElement.scrollHeight;
      window.parent.postMessage({ type: "fiab-aria-resize", height }, "*");
    }
  }

  function getOrCreateChart(id) {
    const el = document.getElementById(id);
    if (!el || typeof window.echarts === "undefined") return null;
    if (!state.charts[id]) {
      state.charts[id] = window.echarts.init(el);
    }
    return state.charts[id];
  }

  function getFilteredDaily(cityData) {
    const daily = cityData.daily || {};
    const allDates = Object.keys(daily).sort();
    if (state.range === "all" || allDates.length === 0) {
      return allDates.map((date) => ({ date, ...daily[date] }));
    }
    const days = Number(state.range);
    const today = new Date();
    const cutoff = new Date(today.getFullYear(), today.getMonth(), today.getDate() - days);
    const cutoffIso = cutoff.toISOString().slice(0, 10);
    const filtered = allDates.filter((d) => d >= cutoffIso);
    return (filtered.length > 0 ? filtered : allDates).map((date) => ({
      date,
      ...daily[date],
    }));
  }

  function setBadge(el, value, limit) {
    if (!el) return;
    if (value === null || value === undefined) {
      el.hidden = true;
      return;
    }
    el.hidden = false;
    if (value > limit) {
      el.className = "kpi-badge warn";
      el.textContent = `Oltre ${limit}`;
    } else {
      el.className = "kpi-badge ok";
      el.textContent = `Entro ${limit}`;
    }
  }

  function formatSensorLabel(cityData, scObj) {
    const ids = scObj?.sensor_ids || (cityData.known_sensors || []).map((s) => s.id);
    if (scObj?.active_sensors > 1) {
      return `${scObj.active_sensors} sensori`;
    }
    if (ids && ids.length > 0) {
      return `#${ids[0]}`;
    }
    if (cityData.sensor_community_id) {
      return `#${cityData.sensor_community_id}`;
    }
    return "civico";
  }

  function renderKPIs(cityData, entries) {
    const thresholds = state.dataset.meta?.thresholds || { pm10: 50, pm25: 25 };
    const minHours = state.dataset.meta?.min_valid_hours || DEFAULT_MIN_VALID_HOURS;
    const hourly = cityData.hourly || [];
    const latestHourlyPm10 = [...hourly].reverse().find((h) => h.pm10 !== undefined && h.pm10 !== null);
    const latestHourlyPm25 = [...hourly].reverse().find((h) => h.pm25 !== undefined && h.pm25 !== null);
    const todayIso = todayRomeIso();
    const tomorrowIso = addDaysIso(todayIso, 1);

    // 1. PM10 MEDIA GIORNALIERA ARPAV
    const kpiPm10Val = document.getElementById("kpi-pm10-val");
    const kpiPm10Badge = document.getElementById("kpi-pm10-badge");
    const kpiPm10Meta = document.getElementById("kpi-pm10-meta");

    const validArpavPm10 = [...entries]
      .reverse()
      .find((e) => e.arpav && e.arpav.pm10 !== undefined && (e.arpav.pm10_hours || 0) >= minHours);
    const anyArpavPm10 = validArpavPm10 || [...entries].reverse().find((e) => e.arpav && e.arpav.pm10 !== undefined);

    if (anyArpavPm10) {
      const val = anyArpavPm10.arpav.pm10;
      kpiPm10Val.textContent = `${formatNum(val)} µg/m³`;
      setBadge(kpiPm10Badge, val, thresholds.pm10);
      kpiPm10Meta.textContent = latestHourlyPm10
        ? `Ultimo aggiornamento: ${formatNum(latestHourlyPm10.pm10)} µg/m³\n(${formatFullHourDateTime(latestHourlyPm10.timestamp)})`
        : `Ultimo aggiornamento: ${formatNum(val)} µg/m³\n(${formatDateIt(anyArpavPm10.date)})`;
    } else {
      kpiPm10Val.textContent = "N/D";
      setBadge(kpiPm10Badge, null, thresholds.pm10);
      kpiPm10Meta.textContent = cityData.arpav_station
        ? "In attesa di rilevazioni ARPAV"
        : "Nessuna centralina ARPAV locale";
    }

    // 2. PM2.5 MEDIA GIORNALIERA UFFICIALE ARPAV (solo dato ufficiale ARPAV)
    const kpiPm25Val = document.getElementById("kpi-pm25-val");
    const kpiPm25Badge = document.getElementById("kpi-pm25-badge");
    const kpiPm25Meta = document.getElementById("kpi-pm25-meta");

    const validArpavPm25 = [...entries]
      .reverse()
      .find((e) => e.arpav && e.arpav.pm25 !== undefined && (e.arpav.pm25_hours || 0) >= minHours);
    const anyArpavPm25 = validArpavPm25 || [...entries].reverse().find((e) => e.arpav && e.arpav.pm25 !== undefined);

    if (anyArpavPm25) {
      const val = anyArpavPm25.arpav.pm25;
      kpiPm25Val.textContent = `${formatNum(val)} µg/m³`;
      setBadge(kpiPm25Badge, val, thresholds.pm25);
      kpiPm25Meta.textContent = latestHourlyPm25
        ? `Ultimo aggiornamento: ${formatNum(latestHourlyPm25.pm25)} µg/m³\n(${formatFullHourDateTime(latestHourlyPm25.timestamp)})`
        : `Ultimo aggiornamento: ${formatNum(val)} µg/m³\n(${formatDateIt(anyArpavPm25.date)})`;
    } else {
      kpiPm25Val.textContent = "N/D";
      setBadge(kpiPm25Badge, null, thresholds.pm25);
      kpiPm25Meta.textContent = cityData.arpav_station
        ? "In attesa di rilevazioni ARPAV"
        : "Nessuna centralina ARPAV locale";
    }

    // 3. Previsione PM10 per il giorno dopo (SPIAIR)
    const kpiFcLabel = document.getElementById("kpi-fc-label");
    const kpiFcVal = document.getElementById("kpi-fc-val");
    const allDaily = cityData.daily || {};
    const allForecastDates = Object.keys(allDaily)
      .sort()
      .filter((d) => allDaily[d]?.forecast && allDaily[d].forecast.min !== undefined);
    const targetFcDate = allDaily[tomorrowIso]?.forecast
      ? tomorrowIso
      : allForecastDates[allForecastDates.length - 1] || tomorrowIso;
    const targetFc = allDaily[targetFcDate]?.forecast;

    kpiFcLabel.textContent = `Previsione PM10 per ${formatShortDate(targetFcDate)} (SPIAIR)`;
    if (targetFc) {
      kpiFcVal.textContent = `${formatNum(targetFc.min, 0)}–${formatNum(targetFc.max, 0)} µg/m³`;
    } else {
      kpiFcVal.textContent = "N/D";
    }

    // 4. Giorni consecutivi fuori norma (precedenti al giorno corrente)
    const kpiExcVal = document.getElementById("kpi-exc-val");
    const kpiExcMeta = document.getElementById("kpi-exc-meta");
    const streak = computeConsecutiveExceedances(cityData, todayIso, thresholds.pm10, minHours);
    kpiExcVal.textContent = streak === null ? "N/D" : `${streak}`;
    kpiExcMeta.textContent = `media ARPAV giornaliera PM10 > ${thresholds.pm10} µg/m³`;
  }

  function renderPm10DailyChart(cityData, entries) {
    const chart = getOrCreateChart("chart-pm10-daily");
    if (!chart) return;

    const thresholds = state.dataset.meta?.thresholds || { pm10: 50, pm25: 25 };
    const minHours = state.dataset.meta?.min_valid_hours || DEFAULT_MIN_VALID_HOURS;

    const labels = entries.map((e) => formatShortDate(e.date));
    const hasValidArpav = entries.some(
      (e) => e.arpav && e.arpav.pm10 !== undefined && (e.arpav.pm10_hours || 0) >= minHours
    );

    const fcBase = entries.map((e) => (e.forecast ? e.forecast.min : null));
    const fcBand = entries.map((e) =>
      e.forecast ? Number((e.forecast.max - e.forecast.min).toFixed(2)) : null
    );
    const fcMid = entries.map((e) =>
      e.forecast ? Number(((e.forecast.min + e.forecast.max) / 2).toFixed(2)) : null
    );
    const arpavSeries = entries.map((e) => {
      if (!e.arpav || e.arpav.pm10 === undefined) return null;
      if (hasValidArpav && (e.arpav.pm10_hours || 0) < minHours) return null;
      return e.arpav.pm10;
    });
    const scSeries = entries.map((e) =>
      e.sensor_community && e.sensor_community.pm10 !== undefined ? e.sensor_community.pm10 : null
    );

    const hasArpav = arpavSeries.some((v) => v !== null);
    const hasSc = scSeries.some((v) => v !== null);

    const legendItems = [
      {
        name: "Previsione SPIAIR",
        icon: "path://M0,4 H4 V6 H0 Z M6,4 H9.5 V6 H6 Z M13,2.8 A2.2,2.2 0 1,0 13,7.2 A2.2,2.2 0 1,0 13,2.8 Z M16.5,4 H20 V6 H16.5 Z M22,4 H26 V6 H22 Z",
        itemStyle: { color: "#d97706" },
      },
    ];
    if (hasArpav) legendItems.push("ARPAV ufficiale");
    if (hasSc) legendItems.push("Sensor.Community");

    const series = [
      {
        name: "_fc_base",
        type: "line",
        stack: "forecast",
        symbol: "none",
        lineStyle: { opacity: 0 },
        areaStyle: { opacity: 0 },
        tooltip: { show: false },
        silent: true,
        data: fcBase,
      },
      {
        name: "_fc_band",
        type: "line",
        stack: "forecast",
        symbol: "none",
        lineStyle: { opacity: 0 },
        itemStyle: { color: "#d97706" },
        areaStyle: { color: "rgba(217, 119, 6, 0.22)" },
        tooltip: { show: false },
        silent: true,
        data: fcBand,
      },
      {
        name: "Previsione SPIAIR",
        type: "line",
        symbol: "circle",
        symbolSize: 5,
        lineStyle: { color: "#d97706", width: 2, type: "dashed" },
        itemStyle: { color: "#d97706" },
        tooltip: { show: false },
        data: fcMid,
        markLine: {
          silent: true,
          symbol: "none",
          lineStyle: { color: "#dc2626", type: "dashed", width: 1.5 },
          label: {
            formatter: `Limite ${thresholds.pm10} µg/m³`,
            position: "insideEndTop",
            color: "#dc2626",
            fontSize: 11,
          },
          data: [{ yAxis: thresholds.pm10 }],
        },
      },
    ];

    if (hasArpav) {
      series.push({
        name: "ARPAV ufficiale",
        type: "line",
        symbol: "circle",
        symbolSize: 7,
        lineStyle: { color: "#0f4c81", width: 2.5 },
        itemStyle: { color: "#0f4c81" },
        connectNulls: false,
        data: arpavSeries,
      });
    }

    if (hasSc) {
      series.push({
        name: "Sensor.Community",
        type: "line",
        symbol: "diamond",
        symbolSize: 7,
        lineStyle: { color: "#15803d", width: 2 },
        itemStyle: { color: "#15803d" },
        connectNulls: false,
        data: scSeries,
      });
    }

    chart.setOption(
      {
        grid: { left: 42, right: 18, top: 38, bottom: 32 },
        legend: {
          top: 0,
          data: legendItems,
          textStyle: { fontSize: 11, color: "#334155" },
        },
        tooltip: {
          trigger: "axis",
          formatter: (params) => {
            if (!params || params.length === 0) return "";
            const idx = params[0].dataIndex;
            const item = entries[idx];
            if (!item) return "";
            const lines = [`<strong>${formatDateIt(item.date)}</strong>`];
            if (item.forecast) {
              lines.push(
                `<span style="color:#d97706">●</span> Previsione SPIAIR: <strong>${formatNum(item.forecast.min, 0)}–${formatNum(item.forecast.max, 0)}</strong> µg/m³`
              );
            }
            if (item.arpav && item.arpav.pm10 !== undefined) {
              const hrs = item.arpav.pm10_hours || 0;
              const cov = hrs < minHours ? ` (parziale ${hrs}/24h)` : ` (${hrs}/24h)`;
              lines.push(
                `<span style="color:#0f4c81">●</span> ARPAV: <strong>${formatNum(item.arpav.pm10)}</strong> µg/m³${cov}`
              );
            }
            if (item.sensor_community && item.sensor_community.pm10 !== undefined) {
              const scCount = item.sensor_community.active_sensors
                ? ` (${formatSensorLabel(cityData, item.sensor_community)})`
                : "";
              lines.push(
                `<span style="color:#15803d">◆</span> Sensor.Community${scCount}: <strong>${formatNum(item.sensor_community.pm10)}</strong> µg/m³`
              );
            }
            return lines.join("<br>");
          },
        },
        xAxis: {
          type: "category",
          data: labels,
          axisLabel: { fontSize: 11, color: "#475569" },
        },
        yAxis: {
          type: "value",
          name: "µg/m³",
          nameTextStyle: { fontSize: 11, color: "#475569" },
          min: 0,
          splitLine: { lineStyle: { color: "#e2e8f0" } },
          axisLabel: { fontSize: 11, color: "#475569" },
        },
        series,
      },
      true
    );

    chart.off("legendselectchanged");
    chart.on("legendselectchanged", (evt) => {
      if (evt.name === "Previsione SPIAIR") {
        const actionType = evt.selected["Previsione SPIAIR"] ? "legendSelect" : "legendUnSelect";
        chart.dispatchAction({ type: actionType, name: "_fc_base" });
        chart.dispatchAction({ type: actionType, name: "_fc_band" });
      }
    });
  }

  function renderHourlyChart(cityData) {
    const card = document.getElementById("card-hourly");
    const hourly = (cityData.hourly || []).slice(-48);
    if (hourly.length === 0) {
      card.hidden = true;
      return;
    }
    card.hidden = false;
    const chart = getOrCreateChart("chart-hourly");
    if (!chart) return;

    const labels = hourly.map((h) => formatHourLabel(h.timestamp));
    const pm10Data = hourly.map((h) => (h.pm10 !== undefined ? h.pm10 : null));
    const pm25Data = hourly.map((h) => (h.pm25 !== undefined ? h.pm25 : null));

    chart.setOption(
      {
        grid: { left: 42, right: 16, top: 34, bottom: 32 },
        legend: {
          top: 0,
          data: ["PM10 (orario)", "PM2.5 (orario)"],
          textStyle: { fontSize: 11, color: "#334155" },
        },
        tooltip: {
          trigger: "axis",
          valueFormatter: (v) => (v !== null && v !== undefined ? `${formatNum(v)} µg/m³` : "—"),
        },
        xAxis: {
          type: "category",
          data: labels,
          axisLabel: { fontSize: 10, color: "#475569" },
        },
        yAxis: {
          type: "value",
          name: "µg/m³",
          nameTextStyle: { fontSize: 11, color: "#475569" },
          min: 0,
          splitLine: { lineStyle: { color: "#e2e8f0" } },
          axisLabel: { fontSize: 11, color: "#475569" },
        },
        series: [
          {
            name: "PM10 (orario)",
            type: "line",
            showSymbol: false,
            smooth: true,
            lineStyle: { color: "#0f4c81", width: 2 },
            itemStyle: { color: "#0f4c81" },
            data: pm10Data,
          },
          {
            name: "PM2.5 (orario)",
            type: "line",
            showSymbol: false,
            smooth: true,
            lineStyle: { color: "#0d9488", width: 2 },
            itemStyle: { color: "#0d9488" },
            data: pm25Data,
          },
        ],
      },
      true
    );
    chart.resize();
  }

  function renderPm25DailyChart(cityData, entries) {
    const card = document.getElementById("card-pm25");
    const thresholds = state.dataset.meta?.thresholds || { pm10: 50, pm25: 25 };
    const minHours = state.dataset.meta?.min_valid_hours || DEFAULT_MIN_VALID_HOURS;

    const hasValidArpav = entries.some(
      (e) => e.arpav && e.arpav.pm25 !== undefined && (e.arpav.pm25_hours || 0) >= minHours
    );
    const arpavPm25 = entries.map((e) => {
      if (!e.arpav || e.arpav.pm25 === undefined) return null;
      if (hasValidArpav && (e.arpav.pm25_hours || 0) < minHours) return null;
      return e.arpav.pm25;
    });
    const scPm25 = entries.map((e) =>
      e.sensor_community && e.sensor_community.pm25 !== undefined ? e.sensor_community.pm25 : null
    );

    const hasAny = arpavPm25.some((v) => v !== null) || scPm25.some((v) => v !== null);
    if (!hasAny) {
      card.hidden = true;
      return;
    }
    card.hidden = false;
    const chart = getOrCreateChart("chart-pm25-daily");
    if (!chart) return;

    const labels = entries.map((e) => formatShortDate(e.date));
    const series = [];
    const legendItems = [];

    if (arpavPm25.some((v) => v !== null)) {
      legendItems.push("ARPAV PM2.5");
      series.push({
        name: "ARPAV PM2.5",
        type: "line",
        symbol: "circle",
        symbolSize: 7,
        lineStyle: { color: "#0f4c81", width: 2.5 },
        itemStyle: { color: "#0f4c81" },
        connectNulls: false,
        data: arpavPm25,
      });
    }

    if (scPm25.some((v) => v !== null)) {
      legendItems.push("Sensor.Community PM2.5");
      series.push({
        name: "Sensor.Community PM2.5",
        type: "line",
        symbol: "diamond",
        symbolSize: 7,
        lineStyle: { color: "#15803d", width: 2 },
        itemStyle: { color: "#15803d" },
        connectNulls: false,
        data: scPm25,
      });
    }

    if (series.length > 0) {
      series[0].markLine = {
        silent: true,
        symbol: "none",
        lineStyle: { color: "#dc2626", type: "dashed", width: 1.5 },
        label: {
          formatter: `Soglia ${thresholds.pm25} µg/m³`,
          position: "insideEndTop",
          color: "#dc2626",
          fontSize: 11,
        },
        data: [{ yAxis: thresholds.pm25 }],
      };
    }

    chart.setOption(
      {
        grid: { left: 42, right: 16, top: 34, bottom: 32 },
        legend: {
          top: 0,
          data: legendItems,
          textStyle: { fontSize: 11, color: "#334155" },
        },
        tooltip: {
          trigger: "axis",
          valueFormatter: (v) => (v !== null && v !== undefined ? `${formatNum(v)} µg/m³` : "—"),
        },
        xAxis: {
          type: "category",
          data: labels,
          axisLabel: { fontSize: 11, color: "#475569" },
        },
        yAxis: {
          type: "value",
          name: "µg/m³",
          nameTextStyle: { fontSize: 11, color: "#475569" },
          min: 0,
          splitLine: { lineStyle: { color: "#e2e8f0" } },
          axisLabel: { fontSize: 11, color: "#475569" },
        },
        series,
      },
      true
    );
    chart.resize();
  }

  function render() {
    if (!state.dataset) return;
    const cityData = state.dataset.cities?.[state.city];
    if (!cityData) return;

    const updatedEl = document.getElementById("last-updated");
    updatedEl.textContent = `Ultimo aggiornamento: ${formatDateTimeIt(state.dataset.meta?.updated_at)}`;

    const entries = getFilteredDaily(cityData);
    const hasScData = entries.some((e) => Boolean(e.sensor_community));
    const noticeEl = document.getElementById("city-notice");
    if (!cityData.arpav_station) {
      noticeEl.hidden = false;
      noticeEl.textContent = hasScData
        ? `Per ${cityData.name} sono visualizzate le previsioni SPIAIR/CAMx e le medie dei sensori civici Sensor.Community locali nei giorni in cui risultano attivi (non è presente una centralina ufficiale ARPAV locale)`
        : `Per ${cityData.name} non è presente una centralina ufficiale ARPAV locale; i dati dei sensori civici Sensor.Community della zona vengono integrati automaticamente nei giorni in cui risultano attivi`;
    } else {
      noticeEl.hidden = true;
    }

    const spiairLegendEl = document.getElementById("spiair-legend-text");
    if (spiairLegendEl) {
      const areaLabel =
        state.city === "castelfranco"
          ? "nel quadrato contenente il centro di Castelfranco"
          : "nel quadrato contenente la centrale di via Lancieri";
      spiairLegendEl.textContent =
        `modello previsionale ARPAV su griglia (~4 km) per oggi, domani e dopodomani ${areaLabel}; indica la fascia min–max prevista per il PM10 medio giornaliero`;
    }

    renderKPIs(cityData, entries);
    renderPm10DailyChart(cityData, entries);
    renderHourlyChart(cityData);
    renderPm25DailyChart(cityData, entries);

    Object.values(state.charts).forEach((ch) => ch.resize());
    postIframeHeight();
  }

  function setupControls() {
    document.querySelectorAll("[data-city]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.city = btn.getAttribute("data-city");
        document.querySelectorAll("[data-city]").forEach((b) => b.classList.toggle("active", b === btn));
        render();
      });
    });

    document.querySelectorAll("[data-range]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.range = btn.getAttribute("data-range");
        document.querySelectorAll("[data-range]").forEach((b) => b.classList.toggle("active", b === btn));
        render();
      });
    });

    window.addEventListener("resize", () => {
      Object.values(state.charts).forEach((ch) => ch.resize());
      postIframeHeight();
    });
  }

  async function init() {
    setupControls();
    try {
      const resp = await fetch(`${DATA_URL}?t=${Date.now()}`, { cache: "no-store" });
      if (!resp.ok) {
        throw new Error(`HTTP ${resp.status}`);
      }
      state.dataset = await resp.json();
      render();
    } catch (err) {
      const errEl = document.getElementById("error-banner");
      errEl.hidden = false;
      errEl.textContent = `Impossibile caricare i dati della qualità dell'aria (${err.message})`;
      document.getElementById("last-updated").textContent = "Dati non disponibili";
    }
  }

  document.addEventListener("DOMContentLoaded", init);
})();
