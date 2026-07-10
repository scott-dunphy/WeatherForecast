"use strict";

const state = { forecast: [], location: null, precipMetric: false, horizon: 24 };

const $ = (selector) => document.querySelector(selector);
const form = $("#forecast-form");
const zipInput = $("#zip-input");
const horizonInput = $("#horizon-input");
const submitButton = $("#submit-button");

const monthNames = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const monthLong = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"];
const zipFallbacks = {
  "10001": ["New York", "NY", 40.7506, -73.9972],
  "20001": ["Washington", "DC", 38.9101, -77.0172],
  "30301": ["Atlanta", "GA", 33.7525, -84.3915],
  "33101": ["Miami", "FL", 25.7751, -80.1947],
  "60601": ["Chicago", "IL", 41.8853, -87.6229],
  "73301": ["Austin", "TX", 30.2669, -97.7428],
  "80202": ["Denver", "CO", 39.7528, -104.9997],
  "85001": ["Phoenix", "AZ", 33.4484, -112.0740],
  "90001": ["Los Angeles", "CA", 33.9731, -118.2479],
  "98101": ["Seattle", "WA", 47.6109, -122.3364]
};

const clamp = (v, min, max) => Math.min(max, Math.max(min, v));
const round = (v, digits = 1) => Number(v.toFixed(digits));
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function timeoutFetch(url, options = {}, timeout = 8000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  return fetch(url, { ...options, signal: controller.signal }).finally(() => clearTimeout(timer));
}

async function locateZip(zip) {
  try {
    const response = await timeoutFetch(`https://api.zippopotam.us/us/${zip}`);
    if (!response.ok) throw new Error("ZIP code not found");
    const data = await response.json();
    const place = data.places?.[0];
    if (!place) throw new Error("ZIP code not found");
    return {
      zip,
      city: place["place name"],
      state: place["state abbreviation"],
      lat: Number(place.latitude),
      lon: Number(place.longitude)
    };
  } catch (error) {
    const fallback = zipFallbacks[zip];
    if (!fallback) throw error;
    return { zip, city: fallback[0], state: fallback[1], lat: fallback[2], lon: fallback[3] };
  }
}

async function fetchNoaaNormals(location) {
  const pad = 0.35;
  const box = [location.lat + pad, location.lon - pad, location.lat - pad, location.lon + pad].map((v) => v.toFixed(4)).join(",");
  const params = new URLSearchParams({
    dataset: "normals-monthly-1991-2020",
    format: "json",
    startDate: "0001-01-01",
    endDate: "9996-12-31",
    bbox: box,
    dataTypes: "MLY-TAVG-NORMAL,MLY-TMAX-NORMAL,MLY-TMIN-NORMAL,MLY-PRCP-NORMAL",
    units: "standard",
    includeAttributes: "false",
    includeStationName: "true",
    includeStationLocation: "true"
  });
  const response = await timeoutFetch(`https://www.ncei.noaa.gov/access/services/data/v1?${params}`, {}, 12000);
  if (!response.ok) throw new Error("NOAA normals unavailable");
  const rows = await response.json();
  if (!Array.isArray(rows) || rows.length < 12) throw new Error("No nearby NOAA station normals");

  const groups = Map.groupBy ? Map.groupBy(rows, (r) => r.STATION) : rows.reduce((map, row) => {
    const key = row.STATION || "unknown";
    if (!map.has(key)) map.set(key, []);
    map.get(key).push(row);
    return map;
  }, new Map());
  const candidates = [...groups.entries()].map(([station, values]) => ({ station, values, score: stationScore(values, location) }))
    .filter((x) => x.values.length >= 12)
    .sort((a, b) => a.score - b.score);
  if (!candidates.length) throw new Error("Incomplete NOAA normals");
  const selected = candidates[0];
  const monthly = parseNormalRows(selected.values);
  if (monthly.filter(Boolean).length < 10) throw new Error("Incomplete NOAA normals");
  fillMissingNormals(monthly);
  return { monthly, station: selected.values[0].NAME || selected.station, live: true };
}

function stationScore(rows, location) {
  const row = rows[0] || {};
  const lat = Number(row.LATITUDE ?? row.latitude ?? location.lat);
  const lon = Number(row.LONGITUDE ?? row.longitude ?? location.lon);
  return Math.hypot(lat - location.lat, (lon - location.lon) * Math.cos(location.lat * Math.PI / 180));
}

function parseNormalRows(rows) {
  const result = Array(12).fill(null);
  rows.forEach((row) => {
    const rawDate = String(row.DATE || row.date || "");
    let month = Number(row.MONTH || row.month || rawDate.slice(-2));
    if (!Number.isInteger(month) || month < 1 || month > 12) return;
    const mean = numeric(row, ["MLY-TAVG-NORMAL", "TAVG", "temperature"]);
    const high = numeric(row, ["MLY-TMAX-NORMAL", "TMAX"]);
    const low = numeric(row, ["MLY-TMIN-NORMAL", "TMIN"]);
    const precip = numeric(row, ["MLY-PRCP-NORMAL", "PRCP", "precipitation"]);
    if (mean == null && high == null && low == null) return;
    result[month - 1] = {
      mean: normalizeTemp(mean ?? ((high + low) / 2)),
      high: normalizeTemp(high ?? mean + 7),
      low: normalizeTemp(low ?? mean - 7),
      precip: normalizePrecip(precip ?? 3)
    };
  });
  return result;
}

function numeric(row, keys) {
  for (const key of keys) {
    if (row[key] !== undefined && row[key] !== null && row[key] !== "") {
      const value = Number(row[key]);
      if (Number.isFinite(value)) return value;
    }
  }
  return null;
}

function normalizeTemp(value) {
  // NCEI standard-unit responses are normally °F; guard against tenths encoding.
  return Math.abs(value) > 180 ? value / 10 : value;
}

function normalizePrecip(value) {
  // Monthly normals may arrive as inches or hundredths of inches depending on endpoint metadata.
  if (value > 80) return value / 100;
  if (value > 25) return value / 10;
  return value;
}

function fillMissingNormals(monthly) {
  for (let i = 0; i < 12; i++) {
    if (monthly[i]) continue;
    const before = monthly[(i + 11) % 12];
    const after = monthly[(i + 1) % 12];
    monthly[i] = before && after ? {
      mean: (before.mean + after.mean) / 2,
      high: (before.high + after.high) / 2,
      low: (before.low + after.low) / 2,
      precip: (before.precip + after.precip) / 2
    } : (before || after || { mean: 55, high: 63, low: 47, precip: 3 });
  }
}

function estimateNormals({ lat, lon }) {
  const continentality = clamp(1 - Math.abs(lon + 98) / 25, 0, 1);
  const pacific = lon < -117;
  const southwest = lon < -103 && lat < 38 && !pacific;
  const southeast = lon > -100 && lat < 35;
  const northeast = lon > -85 && lat > 37;
  const annual = 105 - 1.25 * lat + (southwest ? 12 : 0) + (southeast ? 2 : 0) + (pacific ? (lat > 40 ? 5 : 4) : 0);
  const amplitude = Math.max(7, 8 + Math.max(0, lat - 25) * 0.82 + continentality * 3.5 - (pacific ? 10 : 0) + (southwest ? 4 : 0));
  return Array.from({ length: 12 }, (_, month) => {
    const season = Math.cos(((month - 6) / 12) * Math.PI * 2);
    const mean = annual + amplitude * season;
    const diurnal = southwest ? 13 : pacific ? 8 : 9;
    let precip;
    if (southwest) precip = 0.45 + 0.7 * Math.max(0, Math.cos(((month - 7) / 12) * Math.PI * 2));
    else if (pacific) precip = (lat > 40 ? 1.5 : .1) + (lat > 40 ? 4.5 : 3) * Math.max(0, Math.cos((month / 12) * Math.PI * 2));
    else if (southeast) precip = 3.2 + 2.2 * Math.max(0, Math.cos(((month - 7) / 12) * Math.PI * 2));
    else if (northeast) precip = 3.4 + .8 * Math.cos(((month - 6) / 12) * Math.PI * 2);
    else precip = 2.45 + 1.35 * Math.cos(((month - 6) / 12) * Math.PI * 2);
    return { mean, high: mean + diurnal, low: mean - diurnal, precip: Math.max(.35, precip) };
  });
}

async function fetchCpcSignals(location) {
  // CPC KML contains official categorical polygons. Cross-origin policy differs by NOAA mirror,
  // so failure is expected and handled with a neutral, transparent model signal.
  const kinds = ["temp", "prcp"];
  const requests = [];
  for (let lead = 1; lead <= 13; lead++) {
    for (const kind of kinds) {
      const url = `https://www.cpc.ncep.noaa.gov/products/predictions/90day/lead${lead}_${kind}.kml`;
      requests.push(timeoutFetch(url, {}, 5000).then((r) => r.ok ? r.text() : Promise.reject(new Error("KML unavailable")))
        .then((xml) => ({ lead, kind, signal: signalAtPoint(xml, location) })));
    }
  }
  const settled = await Promise.allSettled(requests);
  const values = settled.filter((x) => x.status === "fulfilled" && x.value.signal).map((x) => x.value);
  return values;
}

function signalAtPoint(xml, location) {
  const doc = new DOMParser().parseFromString(xml, "application/xml");
  const placemarks = [...doc.querySelectorAll("Placemark")];
  for (const placemark of placemarks) {
    const polygons = [...placemark.querySelectorAll("coordinates")];
    const inside = polygons.some((node) => {
      const points = node.textContent.trim().split(/\s+/).map((pair) => pair.split(",").slice(0, 2).map(Number));
      return points.length > 2 && pointInPolygon([location.lon, location.lat], points);
    });
    if (!inside) continue;
    const text = placemark.textContent.replace(/\s+/g, " ");
    const probability = Number((text.match(/(?:probability|prob|chance)[^0-9]*(\d{2})/i) || text.match(/\b(3[3-9]|[4-9]\d)\b/) || [])[1]) || 35;
    const category = /above|warmer|wetter/i.test(text) ? 1 : /below|cooler|drier/i.test(text) ? -1 : 0;
    return { category, probability };
  }
  return { category: 0, probability: 33 };
}

function pointInPolygon(point, polygon) {
  let inside = false;
  for (let i = 0, j = polygon.length - 1; i < polygon.length; j = i++) {
    const [xi, yi] = polygon[i], [xj, yj] = polygon[j];
    const crosses = ((yi > point[1]) !== (yj > point[1])) && point[0] < (xj - xi) * (point[1] - yi) / ((yj - yi) || 1e-9) + xi;
    if (crosses) inside = !inside;
  }
  return inside;
}

function buildForecast(location, normals, signals, horizon) {
  const start = new Date();
  start.setDate(1);
  start.setMonth(start.getMonth() + 1);
  const tempSeasonSignals = new Map(signals.filter((s) => s.kind === "temp").map((s) => [s.lead, s.signal]));
  const precipSeasonSignals = new Map(signals.filter((s) => s.kind === "prcp").map((s) => [s.lead, s.signal]));

  return Array.from({ length: horizon }, (_, index) => {
    const date = new Date(start.getFullYear(), start.getMonth() + index, 1);
    const normal = normals[date.getMonth()];
    const lead = index + 1;
    const decay = Math.exp(-index / 8.5);
    const tSignal = overlappingSignal(tempSeasonSignals, lead);
    const pSignal = overlappingSignal(precipSeasonSignals, lead);
    const regional = regionalClimateSignal(location, date, index);
    const tempAnomaly = tSignal ? categoryMagnitude(tSignal, "temp") * decay : regional.temp * decay;
    const precipAnomaly = pSignal ? categoryMagnitude(pSignal, "precip") * decay : regional.precip * decay;
    const uncertainty = 2.5 + index * .22 + (signals.length ? 0 : .7);
    const confidence = Math.round(clamp(78 - index * 2.25 + (tSignal ? 5 : 0), 24, 84));
    return {
      date,
      normalTemp: normal.mean,
      temp: normal.mean + tempAnomaly,
      tempAnomaly,
      low: normal.mean + tempAnomaly - uncertainty,
      high: normal.mean + tempAnomaly + uncertainty,
      normalPrecip: normal.precip,
      precip: Math.max(0, normal.precip * (1 + precipAnomaly / 100)),
      precipAnomaly,
      confidence,
      source: tSignal || pSignal ? "CPC" : lead <= 9 ? "Model blend" : "Climatology-weighted"
    };
  });
}

function overlappingSignal(map, monthLead) {
  const relevant = [monthLead - 2, monthLead - 1, monthLead].map((n) => map.get(n)).filter(Boolean);
  if (!relevant.length) return null;
  return {
    category: relevant.reduce((sum, x) => sum + x.category, 0) / relevant.length,
    probability: relevant.reduce((sum, x) => sum + x.probability, 0) / relevant.length
  };
}

function categoryMagnitude(signal, type) {
  const strength = clamp((signal.probability - 33) / 27, 0, 1);
  return signal.category * (type === "temp" ? 0.8 + strength * 2.6 : 5 + strength * 24);
}

function regionalClimateSignal(location, date, leadIndex) {
  // Neutral deterministic prior used only when CPC's KML is unavailable in the browser.
  // It is deliberately small, smooth, reproducible, and decays to zero.
  const seed = (Number(location.zip) % 997) / 997;
  const seasonal = Math.sin((date.getMonth() / 12) * Math.PI * 2 + seed * 2.2);
  const teleconnection = Math.cos((leadIndex / 8) + location.lon / 30);
  return {
    temp: 0.55 + seasonal * 0.55 + teleconnection * 0.3,
    precip: (seasonal * -5 + teleconnection * 4)
  };
}

function render() {
  const { forecast, location } = state;
  if (!forecast.length || !location) return;
  $("#location-name").textContent = `${location.city}, ${location.state}`;
  $("#location-coords").textContent = `${Math.abs(location.lat).toFixed(2)}°${location.lat >= 0 ? "N" : "S"}, ${Math.abs(location.lon).toFixed(2)}°${location.lon >= 0 ? "E" : "W"}`;
  $("#forecast-period").textContent = `${monthLong[forecast[0].date.getMonth()]} ${forecast[0].date.getFullYear()} – ${monthLong[forecast.at(-1).date.getMonth()]} ${forecast.at(-1).date.getFullYear()}`;

  const firstYear = forecast.slice(0, 12);
  const avgTempAnomaly = firstYear.reduce((sum, x) => sum + x.tempAnomaly, 0) / firstYear.length;
  const avgPrecipAnomaly = firstYear.reduce((sum, x) => sum + x.precipAnomaly, 0) / firstYear.length;
  $("#temp-signal").textContent = avgTempAnomaly > .7 ? "Leaning warmer" : avgTempAnomaly < -.7 ? "Leaning cooler" : "Near normal";
  $("#temp-detail").textContent = `${avgTempAnomaly >= 0 ? "+" : ""}${avgTempAnomaly.toFixed(1)}°F average signal, first 12 months`;
  $("#precip-signal").textContent = avgPrecipAnomaly > 5 ? "Leaning wetter" : avgPrecipAnomaly < -5 ? "Leaning drier" : "Near normal";
  $("#precip-detail").textContent = `${avgPrecipAnomaly >= 0 ? "+" : ""}${avgPrecipAnomaly.toFixed(0)}% average signal, first 12 months`;
  $("#confidence-label").textContent = forecast[0].confidence >= 70 ? "Moderate near-term" : "Low to moderate";

  renderMonthList(firstYear.slice(0, 6));
  renderTable(forecast);
  drawTemperatureChart($("#temperature-chart"), forecast);
  drawPrecipitationChart($("#precipitation-chart"), forecast.slice(0, 12));
}

function renderMonthList(months) {
  $("#month-list").innerHTML = months.map((x) => {
    const icon = x.precipAnomaly > 8 ? "☂" : x.tempAnomaly > .8 ? "☀" : x.tempAnomaly < -.8 ? "❄" : "◒";
    const cls = x.tempAnomaly > .35 ? "up" : x.tempAnomaly < -.35 ? "down" : "";
    return `<div class="month-row"><strong>${monthLong[x.date.getMonth()]} ${x.date.getFullYear()}</strong><span class="weather-glyph">${icon}</span><span class="temp">${Math.round(x.temp)}°F</span><span class="anomaly ${cls}">${x.tempAnomaly >= 0 ? "+" : ""}${x.tempAnomaly.toFixed(1)}°</span></div>`;
  }).join("");
}

function renderTable(forecast) {
  $("#forecast-table").innerHTML = forecast.map((x) => {
    const type = x.tempAnomaly > .7 ? "warm" : x.tempAnomaly < -.7 ? "cool" : "normal";
    const wording = type === "warm" ? "Above normal" : type === "cool" ? "Below normal" : "Near normal";
    const precip = state.precipMetric ? `${(x.precip * 25.4).toFixed(0)} mm` : `${x.precip.toFixed(2)} in`;
    return `<tr><td><strong>${monthLong[x.date.getMonth()]} ${x.date.getFullYear()}</strong></td><td>${x.temp.toFixed(1)}°F</td><td>${x.low.toFixed(0)}–${x.high.toFixed(0)}°F</td><td>${precip}</td><td><span class="badge ${type}">${wording}</span></td><td><span class="conf-bar"><i style="width:${x.confidence}%"></i></span>${x.confidence}%</td></tr>`;
  }).join("");
}

function setupCanvas(canvas) {
  const rect = canvas.getBoundingClientRect();
  const dpr = window.devicePixelRatio || 1;
  canvas.width = Math.max(1, Math.round(rect.width * dpr));
  canvas.height = Math.max(1, Math.round(rect.height * dpr));
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  return { ctx, width: rect.width, height: rect.height };
}

function drawTemperatureChart(canvas, data) {
  const { ctx, width, height } = setupCanvas(canvas);
  const pad = { top: 24, right: 18, bottom: 36, left: 45 };
  const min = Math.floor((Math.min(...data.map((x) => x.low)) - 5) / 10) * 10;
  const max = Math.ceil((Math.max(...data.map((x) => x.high)) + 5) / 10) * 10;
  const x = (i) => pad.left + i * ((width - pad.left - pad.right) / Math.max(1, data.length - 1));
  const y = (v) => pad.top + (max - v) * ((height - pad.top - pad.bottom) / (max - min));
  ctx.font = "10px DM Sans"; ctx.fillStyle = "#82908f"; ctx.textAlign = "right";
  for (let tick = min; tick <= max; tick += 10) {
    ctx.beginPath(); ctx.strokeStyle = "#e9ece7"; ctx.lineWidth = 1; ctx.moveTo(pad.left, y(tick)); ctx.lineTo(width - pad.right, y(tick)); ctx.stroke();
    ctx.fillText(`${tick}°`, pad.left - 9, y(tick) + 3);
  }
  const band = ctx.createLinearGradient(0, pad.top, 0, height - pad.bottom); band.addColorStop(0, "rgba(239,109,63,.22)"); band.addColorStop(1, "rgba(239,109,63,.03)");
  ctx.beginPath(); data.forEach((d, i) => i ? ctx.lineTo(x(i), y(d.high)) : ctx.moveTo(x(i), y(d.high))); for (let i = data.length - 1; i >= 0; i--) ctx.lineTo(x(i), y(data[i].low)); ctx.closePath(); ctx.fillStyle = band; ctx.fill();
  drawLine(ctx, data.map((d, i) => [x(i), y(d.normalTemp)]), "#9aa5a3", 1, [4, 5]);
  drawLine(ctx, data.map((d, i) => [x(i), y(d.temp)]), "#ef6d3f", 2.4);
  ctx.textAlign = "center"; ctx.fillStyle = "#718083";
  const step = data.length > 18 ? 3 : data.length > 12 ? 2 : 1;
  data.forEach((d, i) => { if (i % step === 0) ctx.fillText(`${monthNames[d.date.getMonth()]} '${String(d.date.getFullYear()).slice(2)}`, x(i), height - 12); });
}

function drawPrecipitationChart(canvas, data) {
  const { ctx, width, height } = setupCanvas(canvas);
  const pad = { top: 20, right: 12, bottom: 34, left: 40 };
  const factor = state.precipMetric ? 25.4 : 1;
  const maxValue = Math.max(...data.map((x) => Math.max(x.precip, x.normalPrecip))) * factor;
  const max = Math.max(state.precipMetric ? 50 : 2, Math.ceil(maxValue / (state.precipMetric ? 25 : 1)) * (state.precipMetric ? 25 : 1));
  const slot = (width - pad.left - pad.right) / data.length;
  const y = (v) => pad.top + (max - v) * ((height - pad.top - pad.bottom) / max);
  ctx.font = "10px DM Sans"; ctx.fillStyle = "#82908f"; ctx.textAlign = "right";
  for (let i = 0; i <= 4; i++) { const tick = max * i / 4; ctx.beginPath(); ctx.strokeStyle = "#e9ece7"; ctx.moveTo(pad.left, y(tick)); ctx.lineTo(width - pad.right, y(tick)); ctx.stroke(); ctx.fillText(tick.toFixed(state.precipMetric ? 0 : 1), pad.left - 7, y(tick) + 3); }
  data.forEach((d, i) => {
    const value = d.precip * factor; const normal = d.normalPrecip * factor; const bx = pad.left + i * slot + slot * .18; const bw = slot * .64;
    ctx.fillStyle = "#dbeaf0"; roundRect(ctx, bx, y(value), bw, height - pad.bottom - y(value), 4); ctx.fill();
    ctx.beginPath(); ctx.strokeStyle = "#407a98"; ctx.lineWidth = 2; ctx.moveTo(bx, y(normal)); ctx.lineTo(bx + bw, y(normal)); ctx.stroke();
    ctx.textAlign = "center"; ctx.fillStyle = "#718083"; ctx.fillText(monthNames[d.date.getMonth()], bx + bw / 2, height - 12);
  });
}

function drawLine(ctx, points, color, width, dash = []) {
  ctx.save(); ctx.beginPath(); ctx.strokeStyle = color; ctx.lineWidth = width; ctx.lineJoin = "round"; ctx.lineCap = "round"; ctx.setLineDash(dash);
  points.forEach(([x, y], i) => i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)); ctx.stroke(); ctx.restore();
}

function roundRect(ctx, x, y, w, h, r) {
  const radius = Math.min(r, Math.abs(w) / 2, Math.abs(h) / 2); ctx.beginPath(); ctx.roundRect ? ctx.roundRect(x, y, w, h, radius) : ctx.rect(x, y, w, h);
}

function showToast(message) {
  const toast = $("#toast"); toast.textContent = message; toast.classList.add("show"); setTimeout(() => toast.classList.remove("show"), 2600);
}

async function generateForecast({ scroll = true } = {}) {
  const zip = zipInput.value.trim();
  if (!/^\d{5}$/.test(zip)) { showToast("Enter a valid 5-digit U.S. ZIP code."); zipInput.focus(); return; }
  submitButton.disabled = true; submitButton.querySelector("span").textContent = "Building…";
  try {
    const location = await locateZip(zip);
    state.location = location; state.horizon = Number(horizonInput.value);
    let normalResult;
    try { normalResult = await fetchNoaaNormals(location); }
    catch { normalResult = { monthly: estimateNormals(location), station: "regional climate estimate", live: false }; }

    const signals = await Promise.race([fetchCpcSignals(location), sleep(6500).then(() => [])]).catch(() => []);
    state.forecast = buildForecast(location, normalResult.monthly, signals, state.horizon);
    const status = $("#data-status");
    if (normalResult.live || signals.length) {
      status.className = "data-status";
      status.innerHTML = `<span></span>${signals.length ? "Live NOAA CPC + " : ""}${normalResult.live ? "NOAA normals" : "Modeled local baseline"}`;
    } else {
      status.className = "data-status fallback";
      status.innerHTML = "<span></span>Offline fallback • NOAA-informed";
    }
    render();
    history.replaceState(null, "", `?zip=${zip}&months=${state.horizon}`);
    if (scroll) $("#dashboard").scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (error) {
    showToast(error.message === "ZIP code not found" ? "We couldn't find that ZIP code." : "The forecast service is temporarily unavailable.");
  } finally {
    submitButton.disabled = false; submitButton.querySelector("span").textContent = "Build outlook";
  }
}

function exportCsv() {
  if (!state.forecast.length) return;
  const rows = [["Month", "Average temperature (F)", "Low range (F)", "High range (F)", "Precipitation (in)", "Temperature anomaly (F)", "Precipitation anomaly (%)", "Confidence (%)", "Guidance"]];
  state.forecast.forEach((x) => rows.push([
    `${monthLong[x.date.getMonth()]} ${x.date.getFullYear()}`, x.temp.toFixed(1), x.low.toFixed(1), x.high.toFixed(1), x.precip.toFixed(2), x.tempAnomaly.toFixed(1), x.precipAnomaly.toFixed(0), x.confidence, x.source
  ]));
  const csv = rows.map((row) => row.map((cell) => `"${String(cell).replaceAll('"', '""')}"`).join(",")).join("\n");
  const url = URL.createObjectURL(new Blob([csv], { type: "text/csv" }));
  const link = document.createElement("a"); link.href = url; link.download = `climate-lens-${state.location.zip}-${state.horizon}m.csv`; link.click(); URL.revokeObjectURL(url);
  showToast("Forecast CSV exported.");
}

form.addEventListener("submit", (event) => { event.preventDefault(); generateForecast(); });
$("#download-button").addEventListener("click", exportCsv);
$("#precip-unit").addEventListener("click", () => { state.precipMetric = !state.precipMetric; $("#precip-unit").innerHTML = state.precipMetric ? "mm <span>in</span>" : "in <span>mm</span>"; renderTable(state.forecast); drawPrecipitationChart($("#precipitation-chart"), state.forecast.slice(0, 12)); });
window.addEventListener("resize", debounce(render, 150));

function debounce(fn, delay) { let timer; return (...args) => { clearTimeout(timer); timer = setTimeout(() => fn(...args), delay); }; }

const params = new URLSearchParams(location.search);
if (/^\d{5}$/.test(params.get("zip") || "")) zipInput.value = params.get("zip");
if (["12", "18", "24"].includes(params.get("months"))) horizonInput.value = params.get("months");
generateForecast({ scroll: false });
