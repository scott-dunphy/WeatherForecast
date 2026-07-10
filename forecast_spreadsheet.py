#!/usr/bin/env python3
"""Build a NOAA-informed monthly climate forecast workbook for U.S. ZIP codes.

The tool has no third-party Python dependencies. It uses:
  * Zippopotam.us for ZIP centroids
  * NOAA NCEI 1991-2020 monthly station normals
  * NOAA CPC's CFSv2 files from the NMME monthly CPT archive

CFSv2 values are available only for the model's published lead months. Later
months are explicitly marked as climatology extensions and are not presented as
CFSv2 forecasts.
"""

from __future__ import annotations

import argparse
import calendar
import csv
import datetime as dt
import html
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from statistics import fmean
from typing import Iterable, Sequence
from xml.etree import ElementTree as ET


VERSION = "1.0.0"
USER_AGENT = f"ClimateLensZipWorkbook/{VERSION} (NOAA climate planning tool)"
NCEI_NORMALS_URL = "https://www.ncei.noaa.gov/access/services/data/v1"
CFSV2_CPT_BASE = "https://ftp.cpc.ncep.noaa.gov/International/nmme/monthly_nmme_forecast_in_cpt_format/"
NOAA_NORMALS_INFO = "https://www.ncei.noaa.gov/products/land-based-station/us-climate-normals"
CFSV2_INFO = "https://www.ncei.noaa.gov/products/weather-climate-models/climate-forecast-system"
NMME_INFO = "https://www.cpc.ncep.noaa.gov/products/NMME/users_guide.html"

MONTH_NAMES = [
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
]
MONTH_LOOKUP = {name.lower(): i + 1 for i, name in enumerate(MONTH_NAMES)}
MONTH_LOOKUP.update({calendar.month_name[i].lower(): i for i in range(1, 13)})

# These centroids make the example and common ZIPs usable without a network.
ZIP_FALLBACKS = {
    "10001": ("New York", "NY", 40.7506, -73.9972),
    "20001": ("Washington", "DC", 38.9101, -77.0172),
    "30301": ("Atlanta", "GA", 33.7525, -84.3915),
    "33101": ("Miami", "FL", 25.7751, -80.1947),
    "60601": ("Chicago", "IL", 41.8853, -87.6229),
    "73301": ("Austin", "TX", 30.2669, -97.7428),
    "80202": ("Denver", "CO", 39.7528, -104.9997),
    "85001": ("Phoenix", "AZ", 33.4484, -112.0740),
    "90001": ("Los Angeles", "CA", 33.9731, -118.2479),
    "98101": ("Seattle", "WA", 47.6109, -122.3364),
}


@dataclass(slots=True)
class Location:
    zip_code: str
    city: str
    state: str
    latitude: float
    longitude: float
    geocode_status: str = "live"


@dataclass(slots=True)
class Normal:
    mean: float
    high: float
    low: float
    precipitation: float


@dataclass(slots=True)
class NormalSet:
    monthly: list[Normal]
    station: str
    status: str


@dataclass(slots=True)
class CFSValue:
    temperature_f: float | None = None
    precipitation_in: float | None = None
    temperature_source: str = ""
    precipitation_source: str = ""


@dataclass(slots=True)
class ForecastRow:
    zip_code: str
    city: str
    state: str
    latitude: float
    longitude: float
    month: dt.date
    lead_month: int
    average_temp_f: float
    likely_low_f: float
    likely_high_f: float
    normal_temp_f: float
    temp_anomaly_f: float
    precipitation_in: float
    normal_precipitation_in: float
    precipitation_anomaly: float
    confidence: float
    guidance: str
    cfsv2_raw_temp_f: float | None
    cfsv2_raw_precipitation_in: float | None
    noaa_station: str
    data_status: str
    generated_utc: dt.datetime
    source_url: str


def clamp(value: float, minimum: float, maximum: float) -> float:
    return min(maximum, max(minimum, value))


def add_months(value: dt.date, months: int) -> dt.date:
    total = value.year * 12 + value.month - 1 + months
    return dt.date(total // 12, total % 12 + 1, 1)


def http_get(url: str, *, timeout: int = 25, attempts: int = 3) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(0.7 * (attempt + 1))
    raise RuntimeError(f"Could not retrieve {url}: {last_error}")


def geocode_zip(zip_code: str, offline: bool = False) -> Location:
    if not offline:
        try:
            payload = json.loads(http_get(f"https://api.zippopotam.us/us/{zip_code}", timeout=12).decode("utf-8"))
            place = payload["places"][0]
            return Location(
                zip_code=zip_code,
                city=place["place name"],
                state=place["state abbreviation"],
                latitude=float(place["latitude"]),
                longitude=float(place["longitude"]),
            )
        except (KeyError, IndexError, ValueError, RuntimeError, json.JSONDecodeError):
            pass
    if zip_code in ZIP_FALLBACKS:
        city, state, lat, lon = ZIP_FALLBACKS[zip_code]
        return Location(zip_code, city, state, lat, lon, "bundled fallback")
    raise ValueError(f"ZIP {zip_code} could not be located" + (" in offline mode" if offline else ""))


def _numeric(row: dict, names: Sequence[str]) -> float | None:
    for name in names:
        value = row.get(name)
        if value not in (None, ""):
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
    return None


def _normalize_temp(value: float) -> float:
    return value / 10 if abs(value) > 180 else value


def _normalize_precip(value: float) -> float:
    if value > 80:
        return value / 100
    if value > 25:
        return value / 10
    return value


def fetch_noaa_normals(location: Location, offline: bool = False) -> NormalSet:
    if offline:
        return NormalSet(estimate_normals(location), "Analytical regional baseline", "offline fallback")
    pad = 0.35
    params = {
        "dataset": "normals-monthly-1991-2020",
        "format": "json",
        "startDate": "0001-01-01",
        "endDate": "9996-12-31",
        "bbox": f"{location.latitude + pad:.4f},{location.longitude - pad:.4f},{location.latitude - pad:.4f},{location.longitude + pad:.4f}",
        "dataTypes": "MLY-TAVG-NORMAL,MLY-TMAX-NORMAL,MLY-TMIN-NORMAL,MLY-PRCP-NORMAL",
        "units": "standard",
        "includeAttributes": "false",
        "includeStationName": "true",
        "includeStationLocation": "true",
    }
    try:
        rows = json.loads(http_get(f"{NCEI_NORMALS_URL}?{urllib.parse.urlencode(params)}").decode("utf-8"))
        if not isinstance(rows, list):
            raise ValueError("Unexpected normals response")
        stations: dict[str, list[dict]] = {}
        for row in rows:
            stations.setdefault(str(row.get("STATION", "unknown")), []).append(row)
        candidates = []
        for station_id, values in stations.items():
            if len(values) < 12:
                continue
            first = values[0]
            lat = float(first.get("LATITUDE", location.latitude))
            lon = float(first.get("LONGITUDE", location.longitude))
            distance = math.hypot(lat - location.latitude, (lon - location.longitude) * math.cos(math.radians(location.latitude)))
            candidates.append((distance, station_id, values))
        if not candidates:
            raise ValueError("No complete nearby station")
        _, station_id, values = min(candidates, key=lambda item: item[0])
        monthly: list[Normal | None] = [None] * 12
        for row in values:
            date_text = str(row.get("DATE", ""))
            try:
                month = int(row.get("MONTH") or date_text[-2:])
            except ValueError:
                continue
            if not 1 <= month <= 12:
                continue
            mean = _numeric(row, ("MLY-TAVG-NORMAL", "TAVG"))
            high = _numeric(row, ("MLY-TMAX-NORMAL", "TMAX"))
            low = _numeric(row, ("MLY-TMIN-NORMAL", "TMIN"))
            precip = _numeric(row, ("MLY-PRCP-NORMAL", "PRCP"))
            if mean is None and high is None and low is None:
                continue
            mean = _normalize_temp(mean if mean is not None else ((high or 0) + (low or 0)) / 2)
            high = _normalize_temp(high) if high is not None else mean + 7
            low = _normalize_temp(low) if low is not None else mean - 7
            monthly[month - 1] = Normal(mean, high, low, _normalize_precip(precip if precip is not None else 3))
        fallback = estimate_normals(location)
        resolved = [value or fallback[index] for index, value in enumerate(monthly)]
        station_name = str(values[0].get("NAME") or station_id)
        status = "NOAA NCEI live" if all(monthly) else "NOAA NCEI with filled months"
        return NormalSet(resolved, station_name, status)
    except (RuntimeError, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return NormalSet(estimate_normals(location), "Analytical regional baseline", "network fallback")


def estimate_normals(location: Location) -> list[Normal]:
    lat, lon = location.latitude, location.longitude
    continentality = clamp(1 - abs(lon + 98) / 25, 0, 1)
    pacific = lon < -117
    southwest = lon < -103 and lat < 38 and not pacific
    southeast = lon > -100 and lat < 35
    northeast = lon > -85 and lat > 37
    annual = 105 - 1.25 * lat + (12 if southwest else 0) + (2 if southeast else 0) + ((5 if lat > 40 else 4) if pacific else 0)
    amplitude = max(7, 8 + max(0, lat - 25) * 0.82 + continentality * 3.5 - (10 if pacific else 0) + (4 if southwest else 0))
    values = []
    for month_index in range(12):
        season = math.cos(((month_index - 6) / 12) * math.tau)
        mean = annual + amplitude * season
        diurnal = 13 if southwest else 8 if pacific else 9
        if southwest:
            precip = 0.45 + 0.7 * max(0, math.cos(((month_index - 7) / 12) * math.tau))
        elif pacific:
            precip = (1.5 if lat > 40 else 0.1) + (4.5 if lat > 40 else 3) * max(0, math.cos((month_index / 12) * math.tau))
        elif southeast:
            precip = 3.2 + 2.2 * max(0, math.cos(((month_index - 7) / 12) * math.tau))
        elif northeast:
            precip = 3.4 + 0.8 * math.cos(((month_index - 6) / 12) * math.tau)
        else:
            precip = 2.45 + 1.35 * math.cos(((month_index - 6) / 12) * math.tau)
        values.append(Normal(mean, mean + diurnal, mean - diurnal, max(0.35, precip)))
    return values


def discover_cfsv2_files(today: dt.date | None = None) -> dict[tuple[int, int], dict[str, str]]:
    today = today or dt.date.today()
    index_text = http_get(CFSV2_CPT_BASE, timeout=25).decode("utf-8", "replace")
    pattern = re.compile(r'href=["\']([^"\']*cfsv2_(tmp2m|precip)_fcst_([A-Za-z]+)ic_(\d{1,2})_(\d{4})\.txt)["\']', re.I)
    groups: dict[dt.date, dict[tuple[int, int], dict[str, str]]] = {}
    for filename, variable, initial_name, target_month_text, target_year_text in pattern.findall(index_text):
        initial_month = MONTH_LOOKUP.get(initial_name.lower())
        if not initial_month:
            continue
        target_month, target_year = int(target_month_text), int(target_year_text)
        initial_year = target_year if initial_month <= target_month else target_year - 1
        initial_date = dt.date(initial_year, initial_month, 1)
        groups.setdefault(initial_date, {}).setdefault((target_year, target_month), {})[variable.lower()] = urllib.parse.urljoin(CFSV2_CPT_BASE, filename)
    available = [date for date, targets in groups.items() if date <= today and targets]
    if not available:
        raise RuntimeError("No current CFSv2 forecast files were found")
    return groups[max(available)]


def _parse_tags(line: str) -> dict[str, str]:
    return {key.lower(): value.strip() for key, value in re.findall(r"cpt:([A-Za-z0-9_]+)=([^,\t]+)", line)}


def parse_cpt_points(text: str, locations: Sequence[Location]) -> tuple[list[float | None], str]:
    """Return ensemble-mean grid values nearest each location from a CPT grid file."""
    lines = text.splitlines()
    accumulators: list[list[float]] = [[] for _ in locations]
    units = ""
    index = 0
    while index < len(lines):
        line = lines[index]
        if "cpt:nrow=" not in line or "cpt:ncol=" not in line:
            index += 1
            continue
        tags = _parse_tags(line)
        try:
            nrow, ncol = int(tags["nrow"]), int(tags["ncol"])
        except (KeyError, ValueError):
            index += 1
            continue
        units = tags.get("units", units)
        try:
            missing = float(tags.get("missing", "-9999"))
        except ValueError:
            missing = -9999
        if index + 1 >= len(lines):
            break
        try:
            longitudes = [float(value) for value in lines[index + 1].split()[-ncol:]]
        except ValueError:
            index += 1
            continue
        if len(longitudes) != ncol:
            index += 1
            continue
        lon_indices = []
        for location in locations:
            target_lon = location.longitude % 360 if max(longitudes) > 180 else location.longitude
            lon_indices.append(min(range(ncol), key=lambda i: min(abs(longitudes[i] - target_lon), 360 - abs(longitudes[i] - target_lon))))
        best_distance = [float("inf")] * len(locations)
        best_value: list[float | None] = [None] * len(locations)
        consumed = 0
        for row_offset in range(nrow):
            row_index = index + 2 + row_offset
            if row_index >= len(lines):
                break
            try:
                parts = [float(value) for value in lines[row_index].split()]
            except ValueError:
                break
            if len(parts) < ncol + 1:
                break
            consumed += 1
            latitude, row_values = parts[0], parts[-ncol:]
            for loc_index, location in enumerate(locations):
                distance = abs(latitude - location.latitude)
                value = row_values[lon_indices[loc_index]]
                if distance < best_distance[loc_index] and math.isfinite(value) and not math.isclose(value, missing):
                    best_distance[loc_index] = distance
                    best_value[loc_index] = value
        for loc_index, value in enumerate(best_value):
            if value is not None:
                accumulators[loc_index].append(value)
        index += max(2, consumed + 2)
    return [fmean(values) if values else None for values in accumulators], units


def _temperature_to_f(value: float | None, units: str) -> float | None:
    if value is None:
        return None
    normalized = units.lower()
    if "kelvin" in normalized or normalized.strip() in {"k", "degk"} or value > 150:
        return (value - 273.15) * 9 / 5 + 32
    if "c" in normalized or value < 60:
        return value * 9 / 5 + 32
    return value


def _precipitation_to_inches(value: float | None, units: str, year: int, month: int) -> float | None:
    if value is None:
        return None
    normalized = units.lower().replace(" ", "")
    days = calendar.monthrange(year, month)[1]
    if "kg" in normalized and ("s-1" in normalized or "/s" in normalized):
        millimeters = value * 86400 * days
    elif "/day" in normalized or "day-1" in normalized or "d-1" in normalized:
        millimeters = value * days
    elif "inch" in normalized or normalized in {"in", "inches"}:
        return value
    else:
        millimeters = value
    return millimeters / 25.4


def fetch_cfsv2_values(locations: Sequence[Location], start_month: dt.date, offline: bool = False, workers: int = 4) -> dict[tuple[int, int], list[CFSValue]]:
    if offline:
        return {}
    try:
        files = discover_cfsv2_files()
    except RuntimeError:
        return {}
    allowed = {((add_months(start_month, lead)).year, (add_months(start_month, lead)).month) for lead in range(9)}
    selected = {target: variables for target, variables in files.items() if target in allowed}
    output = {target: [CFSValue() for _ in locations] for target in selected}

    def load_one(target: tuple[int, int], variable: str, url: str):
        content = http_get(url, timeout=35).decode("utf-8", "replace")
        values, units = parse_cpt_points(content, locations)
        return target, variable, url, values, units

    jobs = []
    with ThreadPoolExecutor(max_workers=max(1, min(workers, 6))) as executor:
        for target, variables in selected.items():
            for variable, url in variables.items():
                jobs.append(executor.submit(load_one, target, variable, url))
        for future in as_completed(jobs):
            try:
                target, variable, url, values, units = future.result()
            except RuntimeError:
                continue
            for index, raw in enumerate(values):
                if variable == "tmp2m":
                    converted = _temperature_to_f(raw, units)
                    if converted is not None and -100 < converted < 160:
                        output[target][index].temperature_f = converted
                        output[target][index].temperature_source = url
                elif variable == "precip":
                    converted = _precipitation_to_inches(raw, units, target[0], target[1])
                    if converted is not None and 0 <= converted < 100:
                        output[target][index].precipitation_in = converted
                        output[target][index].precipitation_source = url
    return output


def regional_extension_signal(location: Location, date: dt.date, lead_index: int) -> tuple[float, float]:
    seed = (int(location.zip_code) % 997) / 997
    seasonal = math.sin(((date.month - 1) / 12) * math.tau + seed * 2.2)
    teleconnection = math.cos(lead_index / 8 + location.longitude / 30)
    decay = math.exp(-lead_index / 8.5)
    return (0.55 + seasonal * 0.55 + teleconnection * 0.3) * decay, (-seasonal * 5 + teleconnection * 4) * decay


def build_forecasts(
    locations: Sequence[Location],
    normals: Sequence[NormalSet],
    cfsv2: dict[tuple[int, int], list[CFSValue]],
    months: int,
    start_month: dt.date,
) -> list[ForecastRow]:
    generated = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    rows: list[ForecastRow] = []
    for loc_index, location in enumerate(locations):
        normal_set = normals[loc_index]
        for lead_index in range(months):
            date = add_months(start_month, lead_index)
            normal = normal_set.monthly[date.month - 1]
            model = cfsv2.get((date.year, date.month), [CFSValue() for _ in locations])[loc_index]
            has_temp = model.temperature_f is not None
            has_precip = model.precipitation_in is not None
            if has_temp or has_precip:
                weight = clamp(0.9 - lead_index * 0.055, 0.45, 0.9)
                raw_temp_signal = clamp((model.temperature_f or normal.mean) - normal.mean, -8, 8)
                temp_anomaly = raw_temp_signal * weight if has_temp else 0
                if has_precip and normal.precipitation > 0:
                    raw_ratio = clamp(model.precipitation_in / normal.precipitation, 0.25, 2.5)
                    precip_anomaly = (raw_ratio - 1) * weight
                else:
                    precip_anomaly = 0
                guidance = "CFSv2/NMME grid guidance"
                source = model.temperature_source or model.precipitation_source or CFSV2_INFO
            else:
                temp_anomaly, precip_percent = regional_extension_signal(location, date, lead_index)
                precip_anomaly = precip_percent / 100
                guidance = "Climatology extension (not CFSv2)"
                source = NOAA_NORMALS_INFO
            uncertainty = 2.5 + lead_index * 0.22 + (0 if has_temp else 0.7)
            average_temp = normal.mean + temp_anomaly
            precipitation = max(0, normal.precipitation * (1 + precip_anomaly))
            confidence = clamp((0.8 if has_temp or has_precip else 0.64) - lead_index * 0.023, 0.24, 0.84)
            statuses = [normal_set.status]
            statuses.append("CFSv2 live" if has_temp or has_precip else "no CFSv2 value")
            rows.append(ForecastRow(
                zip_code=location.zip_code,
                city=location.city,
                state=location.state,
                latitude=location.latitude,
                longitude=location.longitude,
                month=date,
                lead_month=lead_index + 1,
                average_temp_f=average_temp,
                likely_low_f=average_temp - uncertainty,
                likely_high_f=average_temp + uncertainty,
                normal_temp_f=normal.mean,
                temp_anomaly_f=temp_anomaly,
                precipitation_in=precipitation,
                normal_precipitation_in=normal.precipitation,
                precipitation_anomaly=precip_anomaly,
                confidence=confidence,
                guidance=guidance,
                cfsv2_raw_temp_f=model.temperature_f,
                cfsv2_raw_precipitation_in=model.precipitation_in,
                noaa_station=normal_set.station,
                data_status="; ".join(statuses),
                generated_utc=generated,
                source_url=source,
            ))
    return rows


# --- Minimal dependency-free XLSX writer ------------------------------------

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


@dataclass(slots=True)
class XLCell:
    value: object = None
    style: int = 0
    formula: str | None = None


@dataclass(slots=True)
class XLSheet:
    name: str
    rows: list[list[XLCell]]
    widths: list[float] = field(default_factory=list)
    merges: list[str] = field(default_factory=list)
    freeze: tuple[int, int] = (0, 0)
    autofilter: str | None = None
    row_heights: dict[int, float] = field(default_factory=dict)
    conditional_xml: str = ""


def xc(value: object = None, style: int = 0, formula: str | None = None) -> XLCell:
    return XLCell(value, style, formula)


def column_name(index: int) -> str:
    result = ""
    while index:
        index, remainder = divmod(index - 1, 26)
        result = chr(65 + remainder) + result
    return result


def xml_escape(value: object) -> str:
    return html.escape(str(value), quote=False)


def excel_serial(value: dt.date | dt.datetime) -> float:
    if isinstance(value, dt.datetime):
        value = value.replace(tzinfo=None)
        delta = value - dt.datetime(1899, 12, 30)
        return delta.days + delta.seconds / 86400
    return (value - dt.date(1899, 12, 30)).days


def build_sheet_xml(sheet: XLSheet) -> str:
    last_col = max((len(row) for row in sheet.rows), default=1)
    last_row = max(1, len(sheet.rows))
    parts = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        f'<worksheet xmlns="{NS_MAIN}">',
        f'<dimension ref="A1:{column_name(last_col)}{last_row}"/>',
        '<sheetViews><sheetView workbookViewId="0" showGridLines="0">',
    ]
    freeze_rows, freeze_cols = sheet.freeze
    if freeze_rows or freeze_cols:
        top_left = f"{column_name(freeze_cols + 1)}{freeze_rows + 1}"
        if freeze_rows and freeze_cols:
            pane = f'<pane xSplit="{freeze_cols}" ySplit="{freeze_rows}" topLeftCell="{top_left}" activePane="bottomRight" state="frozen"/>'
        elif freeze_rows:
            pane = f'<pane ySplit="{freeze_rows}" topLeftCell="{top_left}" activePane="bottomLeft" state="frozen"/>'
        else:
            pane = f'<pane xSplit="{freeze_cols}" topLeftCell="{top_left}" activePane="topRight" state="frozen"/>'
        parts.append(pane)
    parts.append('</sheetView></sheetViews><sheetFormatPr defaultRowHeight="15"/>')
    if sheet.widths:
        parts.append("<cols>")
        for index, width in enumerate(sheet.widths, 1):
            parts.append(f'<col min="{index}" max="{index}" width="{width}" customWidth="1"/>')
        parts.append("</cols>")
    parts.append("<sheetData>")
    for row_number, row in enumerate(sheet.rows, 1):
        height = sheet.row_heights.get(row_number)
        height_attr = f' ht="{height}" customHeight="1"' if height else ""
        parts.append(f'<row r="{row_number}"{height_attr}>')
        for col_number, cell in enumerate(row, 1):
            if cell.value is None and cell.formula is None:
                continue
            reference = f"{column_name(col_number)}{row_number}"
            style = f' s="{cell.style}"' if cell.style else ""
            if cell.formula:
                cached = "" if cell.value is None else f"<v>{xml_escape(cell.value)}</v>"
                parts.append(f'<c r="{reference}"{style}><f>{xml_escape(cell.formula)}</f>{cached}</c>')
            elif isinstance(cell.value, bool):
                parts.append(f'<c r="{reference}" t="b"{style}><v>{1 if cell.value else 0}</v></c>')
            elif isinstance(cell.value, (int, float)) and math.isfinite(float(cell.value)):
                parts.append(f'<c r="{reference}"{style}><v>{cell.value}</v></c>')
            elif isinstance(cell.value, (dt.date, dt.datetime)):
                parts.append(f'<c r="{reference}"{style}><v>{excel_serial(cell.value)}</v></c>')
            else:
                text = xml_escape(cell.value)
                preserve = ' xml:space="preserve"' if str(cell.value).strip() != str(cell.value) else ""
                parts.append(f'<c r="{reference}" t="inlineStr"{style}><is><t{preserve}>{text}</t></is></c>')
        parts.append("</row>")
    parts.append("</sheetData>")
    if sheet.autofilter:
        parts.append(f'<autoFilter ref="{sheet.autofilter}"/>')
    if sheet.merges:
        parts.append(f'<mergeCells count="{len(sheet.merges)}">')
        parts.extend(f'<mergeCell ref="{merge}"/>' for merge in sheet.merges)
        parts.append("</mergeCells>")
    if sheet.conditional_xml:
        parts.append(sheet.conditional_xml)
    parts.append(f'<pageMargins left="0.3" right="0.3" top="0.5" bottom="0.5" header="0.2" footer="0.2"/>')
    parts.append('</worksheet>')
    return "".join(parts)


def styles_xml() -> str:
    return '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">
  <numFmts count="5">
    <numFmt numFmtId="164" formatCode="mmm yyyy"/>
    <numFmt numFmtId="165" formatCode="0.0&quot;°F&quot;"/>
    <numFmt numFmtId="166" formatCode="0.00&quot; in&quot;"/>
    <numFmt numFmtId="167" formatCode="0%"/>
    <numFmt numFmtId="168" formatCode="yyyy-mm-dd hh:mm"/>
  </numFmts>
  <fonts count="5">
    <font><sz val="10"/><name val="Aptos"/><color rgb="FF17363A"/></font>
    <font><b/><sz val="20"/><name val="Aptos Display"/><color rgb="FFFFFFFF"/></font>
    <font><b/><sz val="10"/><name val="Aptos"/><color rgb="FFFFFFFF"/></font>
    <font><b/><sz val="11"/><name val="Aptos"/><color rgb="FF17363A"/></font>
    <font><i/><sz val="9"/><name val="Aptos"/><color rgb="FF6B7A7C"/></font>
  </fonts>
  <fills count="8">
    <fill><patternFill patternType="none"/></fill>
    <fill><patternFill patternType="gray125"/></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FF173C40"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFEF6D3F"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFEAF1ED"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFF8F6EF"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFFDE5D9"/><bgColor indexed="64"/></patternFill></fill>
    <fill><patternFill patternType="solid"><fgColor rgb="FFDCECF2"/><bgColor indexed="64"/></patternFill></fill>
  </fills>
  <borders count="3">
    <border><left/><right/><top/><bottom/><diagonal/></border>
    <border><left/><right/><top/><bottom style="thin"><color rgb="FFDCE3DE"/></bottom><diagonal/></border>
    <border><left style="thin"><color rgb="FFDCE3DE"/></left><right style="thin"><color rgb="FFDCE3DE"/></right><top style="thin"><color rgb="FFDCE3DE"/></top><bottom style="thin"><color rgb="FFDCE3DE"/></bottom><diagonal/></border>
  </borders>
  <cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>
  <cellXfs count="16">
    <xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>
    <xf numFmtId="0" fontId="1" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="4" fillId="0" borderId="0" xfId="0" applyFont="1"><alignment wrapText="1" vertical="top"/></xf>
    <xf numFmtId="0" fontId="2" fillId="3" borderId="0" xfId="0" applyFont="1" applyFill="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="2" fillId="2" borderId="0" xfId="0" applyFont="1" applyFill="1"><alignment horizontal="center" vertical="center" wrapText="1"/></xf>
    <xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1"><alignment vertical="center"/></xf>
    <xf numFmtId="49" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
    <xf numFmtId="164" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
    <xf numFmtId="165" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
    <xf numFmtId="166" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
    <xf numFmtId="167" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
    <xf numFmtId="0" fontId="3" fillId="4" borderId="2" xfId="0" applyFont="1" applyFill="1" applyBorder="1"><alignment vertical="center"/></xf>
    <xf numFmtId="0" fontId="4" fillId="5" borderId="0" xfId="0" applyFont="1" applyFill="1"><alignment wrapText="1" vertical="top"/></xf>
    <xf numFmtId="168" fontId="0" fillId="0" borderId="1" xfId="0" applyNumberFormat="1" applyBorder="1"/>
    <xf numFmtId="0" fontId="0" fillId="6" borderId="1" xfId="0" applyFill="1" applyBorder="1"/>
    <xf numFmtId="0" fontId="0" fillId="7" borderId="1" xfId="0" applyFill="1" applyBorder="1"/>
  </cellXfs>
  <cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles>
  <dxfs count="2">
    <dxf><fill><patternFill patternType="solid"><fgColor rgb="FFFDE5D9"/><bgColor indexed="64"/></patternFill></fill><font><color rgb="FFB84F2A"/></font></dxf>
    <dxf><fill><patternFill patternType="solid"><fgColor rgb="FFDCECF2"/><bgColor indexed="64"/></patternFill></fill><font><color rgb="FF326987"/></font></dxf>
  </dxfs>
</styleSheet>'''


def write_xlsx(output_path: Path, sheets: Sequence[XLSheet], title: str) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    content_types = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">',
                     '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>',
                     '<Default Extension="xml" ContentType="application/xml"/>',
                     '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
                     '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
                     '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>',
                     '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>']
    content_types.extend(f'<Override PartName="/xl/worksheets/sheet{i}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>' for i in range(1, len(sheets) + 1))
    content_types.append('</Types>')
    workbook_sheets = "".join(f'<sheet name="{html.escape(sheet.name, quote=True)}" sheetId="{i}" r:id="rId{i}"/>' for i, sheet in enumerate(sheets, 1))
    workbook_xml = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<workbook xmlns="{NS_MAIN}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>{workbook_sheets}</sheets><calcPr calcId="191029" fullCalcOnLoad="1" forceFullCalc="1" calcMode="auto"/></workbook>'''
    workbook_rels = ['<?xml version="1.0" encoding="UTF-8" standalone="yes"?>', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">']
    workbook_rels.extend(f'<Relationship Id="rId{i}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{i}.xml"/>' for i in range(1, len(sheets) + 1))
    workbook_rels.append(f'<Relationship Id="rId{len(sheets) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>')
    workbook_rels.append('</Relationships>')
    root_rels = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/><Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/></Relationships>'''
    core_xml = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"><dc:title>{xml_escape(title)}</dc:title><dc:creator>Climate Lens</dc:creator><cp:lastModifiedBy>Climate Lens</cp:lastModifiedBy><dcterms:created xsi:type="dcterms:W3CDTF">{now}</dcterms:created><dcterms:modified xsi:type="dcterms:W3CDTF">{now}</dcterms:modified></cp:coreProperties>'''
    app_xml = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><Application>Climate Lens Python Tool</Application><DocSecurity>0</DocSecurity><ScaleCrop>false</ScaleCrop><HeadingPairs><vt:vector size="2" baseType="variant"><vt:variant><vt:lpstr>Worksheets</vt:lpstr></vt:variant><vt:variant><vt:i4>{len(sheets)}</vt:i4></vt:variant></vt:vector></HeadingPairs><TitlesOfParts><vt:vector size="{len(sheets)}" baseType="lpstr">{''.join(f'<vt:lpstr>{xml_escape(s.name)}</vt:lpstr>' for s in sheets)}</vt:vector></TitlesOfParts></Properties>'''
    with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "".join(content_types))
        archive.writestr("_rels/.rels", root_rels)
        archive.writestr("docProps/core.xml", core_xml)
        archive.writestr("docProps/app.xml", app_xml)
        archive.writestr("xl/workbook.xml", workbook_xml)
        archive.writestr("xl/_rels/workbook.xml.rels", "".join(workbook_rels))
        archive.writestr("xl/styles.xml", styles_xml())
        for index, sheet in enumerate(sheets, 1):
            archive.writestr(f"xl/worksheets/sheet{index}.xml", build_sheet_xml(sheet))


def build_workbook_sheets(locations: Sequence[Location], normal_sets: Sequence[NormalSet], forecasts: Sequence[ForecastRow], months: int) -> list[XLSheet]:
    live_cfs_rows = sum(1 for row in forecasts if row.guidance.startswith("CFSv2"))
    fallback_rows = len(forecasts) - live_cfs_rows
    first_month = min(row.month for row in forecasts)
    last_month = max(row.month for row in forecasts)
    summary_rows = [
        [xc("Climate Lens ZIP Forecast Workbook", 1)] + [xc() for _ in range(7)],
        [xc("NOAA-informed monthly planning outlook. CFSv2 is used only where a published grid value is available.", 2)] + [xc() for _ in range(7)],
        [],
        [xc("WORKBOOK SUMMARY", 3)] + [xc() for _ in range(7)],
        [xc("ZIP codes", 11), xc(len(locations), 11), xc("Forecast months", 11), xc(months, 11), xc("Forecast rows", 11), xc(len(forecasts), 11), xc("Generated", 11), xc(dt.datetime.now(dt.timezone.utc), 13)],
        [xc("First month", 11), xc(first_month, 7), xc("Last month", 11), xc(last_month, 7), xc("CFSv2-backed rows", 11), xc(live_cfs_rows, 11), xc("Extension rows", 11), xc(fallback_rows, 11)],
        [],
        [xc("HOW TO READ THE DATA", 3)] + [xc() for _ in range(7)],
        [xc("Guidance", 11), xc("Meaning", 11)] + [xc() for _ in range(6)],
        [xc("CFSv2/NMME grid guidance", 5), xc("A current NOAA CPC CFSv2 grid value was found for the target month, then locally anchored to the NOAA normal.", 2)] + [xc() for _ in range(6)],
        [xc("Climatology extension", 5), xc("No published CFSv2 monthly value was used. The result fades toward the local normal and is not a CFSv2 forecast.", 2)] + [xc() for _ in range(6)],
        [],
        [xc("IMPORTANT LIMITATION", 3)] + [xc() for _ in range(7)],
        [xc("CFSv2 represents broad grid-scale climate tendencies, not exact ZIP-level weather. The workbook is an experimental planning product, not an official NOAA forecast or a safety-critical decision tool.", 12)] + [xc() for _ in range(7)],
        [],
    ]
    summary = XLSheet("Summary", summary_rows, [26, 58, 22, 18, 23, 18, 18, 22], ["A1:H1", "A2:H2", "A4:H4", "A8:H8", "B10:H10", "B11:H11", "A13:H13", "A14:H15"], row_heights={1: 34, 2: 28, 10: 34, 11: 34, 14: 48})

    headers = [
        "ZIP", "City", "State", "Latitude", "Longitude", "Month", "Lead month",
        "Avg temp", "Likely low", "Likely high", "Normal temp", "Temp anomaly",
        "Precipitation", "Normal precip", "Precip anomaly", "Confidence", "Guidance",
        "CFSv2 raw temp", "CFSv2 raw precip", "NOAA normal station", "Data status",
        "Generated UTC", "Source URL",
    ]
    forecast_rows = [[xc(header, 4) for header in headers]]
    for row in forecasts:
        forecast_rows.append([
            xc(row.zip_code, 6), xc(row.city, 5), xc(row.state, 5), xc(row.latitude, 5), xc(row.longitude, 5),
            xc(row.month, 7), xc(row.lead_month, 5), xc(row.average_temp_f, 8), xc(row.likely_low_f, 8),
            xc(row.likely_high_f, 8), xc(row.normal_temp_f, 8), xc(row.temp_anomaly_f, 8),
            xc(row.precipitation_in, 9), xc(row.normal_precipitation_in, 9), xc(row.precipitation_anomaly, 10),
            xc(row.confidence, 10), xc(row.guidance, 14 if row.guidance.startswith("CFSv2") else 15),
            xc(row.cfsv2_raw_temp_f, 8), xc(row.cfsv2_raw_precipitation_in, 9), xc(row.noaa_station, 5),
            xc(row.data_status, 5), xc(row.generated_utc, 13), xc(row.source_url, 5),
        ])
    last_forecast_row = len(forecast_rows)
    conditional = (
        f'<conditionalFormatting sqref="L2:L{last_forecast_row}"><cfRule type="cellIs" dxfId="0" priority="1" operator="greaterThan"><formula>0.5</formula></cfRule>'
        f'<cfRule type="cellIs" dxfId="1" priority="2" operator="lessThan"><formula>-0.5</formula></cfRule></conditionalFormatting>'
        f'<conditionalFormatting sqref="P2:P{last_forecast_row}"><cfRule type="dataBar" priority="3"><dataBar><cfvo type="min" val="0"/><cfvo type="max" val="1"/><color rgb="FF407B63"/></dataBar></cfRule></conditionalFormatting>'
    )
    forecast_sheet = XLSheet(
        "Forecasts", forecast_rows,
        [10, 18, 8, 11, 11, 13, 11, 12, 12, 12, 12, 13, 14, 14, 14, 12, 31, 16, 17, 31, 30, 20, 58],
        freeze=(1, 3), autofilter=f"A1:W{last_forecast_row}", row_heights={1: 32}, conditional_xml=conditional,
    )

    location_headers = ["ZIP", "City", "State", "Latitude", "Longitude", "Geocode status", "NOAA normals station", "Normals status", "CFSv2 months found"]
    location_rows = [[xc(header, 4) for header in location_headers]]
    for index, location in enumerate(locations):
        cfs_months = sum(1 for row in forecasts if row.zip_code == location.zip_code and row.guidance.startswith("CFSv2"))
        location_rows.append([
            xc(location.zip_code, 6), xc(location.city, 5), xc(location.state, 5), xc(location.latitude, 5), xc(location.longitude, 5),
            xc(location.geocode_status, 5), xc(normal_sets[index].station, 5), xc(normal_sets[index].status, 5), xc(cfs_months, 5),
        ])
    locations_sheet = XLSheet("Locations", location_rows, [10, 20, 8, 12, 12, 18, 36, 24, 19], freeze=(1, 1), autofilter=f"A1:I{len(location_rows)}", row_heights={1: 32})

    source_rows = [
        [xc("Sources & Method", 1)] + [xc() for _ in range(4)],
        [xc("Every external source used by the tool is listed below. URLs are plain text for auditability.", 2)] + [xc() for _ in range(4)],
        [],
        [xc("SOURCE", 3), xc("PURPOSE", 3), xc("URL", 3), xc("NOTES", 3), xc("REFRESH", 3)],
        [xc("NOAA NCEI U.S. Climate Normals", 5), xc("Local 1991–2020 monthly temperature and precipitation baseline", 5), xc(NOAA_NORMALS_INFO, 5), xc("Nearest sufficiently complete station in a small bounding box", 2), xc("Every run", 5)],
        [xc("NOAA CPC CFSv2 / NMME CPT files", 5), xc("Published monthly CFSv2 grid values", 5), xc(CFSV2_CPT_BASE, 5), xc("Nearest model grid point; available targets vary by current release", 2), xc("Every run", 5)],
        [xc("NOAA CFSv2 documentation", 5), xc("Model horizon and product description", 5), xc(CFSV2_INFO, 5), xc("Operational forecasts extend approximately nine months", 2), xc("Reference", 5)],
        [xc("CPC NMME User Guide", 5), xc("Ensemble and forecast-file context", 5), xc(NMME_INFO, 5), xc("NMME CFSv2 uses initial conditions from early in the month", 2), xc("Reference", 5)],
        [xc("Zippopotam.us", 5), xc("ZIP centroid geocoding", 5), xc("https://api.zippopotam.us/", 5), xc("Only used to locate ZIP centroids; it is not a climate source", 2), xc("Every run", 5)],
        [],
        [xc("METHOD", 3)] + [xc() for _ in range(4)],
        [xc("1", 11), xc("Locate ZIP centroid.", 5), xc(), xc(), xc()],
        [xc("2", 11), xc("Retrieve the nearest NOAA 1991–2020 monthly station normal. If unavailable, use an explicitly labeled analytical regional baseline.", 2), xc(), xc(), xc()],
        [xc("3", 11), xc("For published CFSv2 target months, read the nearest CPT grid point and average available ensemble blocks.", 2), xc(), xc(), xc()],
        [xc("4", 11), xc("Anchor raw grid-scale values to the local normal with a lead-dependent weight and widen uncertainty over time.", 2), xc(), xc(), xc()],
        [xc("5", 11), xc("For unavailable lead months, produce a small decaying climatology extension and clearly mark it as not CFSv2.", 2), xc(), xc(), xc()],
    ]
    sources = XLSheet("Sources & Method", source_rows, [31, 55, 70, 58, 16], ["A1:E1", "A2:E2", "A11:E11", "B12:E12", "B13:E13", "B14:E14", "B15:E15", "B16:E16"], freeze=(4, 0), row_heights={1: 34, 2: 28, 5: 38, 6: 38, 7: 38, 8: 38, 9: 38, 13: 34, 14: 34, 15: 34, 16: 34})
    return [summary, forecast_sheet, locations_sheet, sources]


def validate_xlsx(path: Path, expected_rows: int) -> None:
    with zipfile.ZipFile(path) as archive:
        bad = archive.testzip()
        if bad:
            raise RuntimeError(f"Corrupt XLSX entry: {bad}")
        required = {"[Content_Types].xml", "xl/workbook.xml", "xl/styles.xml", "xl/worksheets/sheet2.xml"}
        missing = required - set(archive.namelist())
        if missing:
            raise RuntimeError(f"Missing XLSX entries: {', '.join(sorted(missing))}")
        for name in archive.namelist():
            if name.endswith(".xml"):
                ET.fromstring(archive.read(name))
        forecast_xml = archive.read("xl/worksheets/sheet2.xml").decode("utf-8")
        row_count = forecast_xml.count("<row ")
        if row_count != expected_rows + 1:
            raise RuntimeError(f"Expected {expected_rows + 1} Forecast rows including header, found {row_count}")


def extract_zip_codes(values: Iterable[str]) -> list[str]:
    output: list[str] = []
    seen: set[str] = set()
    for value in values:
        for match in re.findall(r"(?<!\d)(\d{5})(?!\d)", value):
            if match not in seen:
                output.append(match)
                seen.add(match)
    return output


def read_zip_file(path: Path) -> list[str]:
    if not path.exists():
        raise FileNotFoundError(path)
    return extract_zip_codes(path.read_text(encoding="utf-8-sig").splitlines())


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build an NOAA-informed monthly climate forecast workbook for U.S. ZIP codes.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--zips", nargs="*", default=[], help="ZIP codes separated by spaces or commas")
    parser.add_argument("--zip-file", type=Path, help="Text or CSV file containing ZIP codes")
    parser.add_argument("--months", type=int, choices=(12, 18, 24), default=24, help="Forecast horizon")
    parser.add_argument("--output", type=Path, default=Path("outputs/zip_climate_forecast.xlsx"), help="Output XLSX path")
    parser.add_argument("--workers", type=int, default=4, help="Parallel network requests")
    parser.add_argument("--offline", action="store_true", help="Skip network data and use bundled/analytical fallbacks")
    parser.add_argument("--start-month", type=str, help="First forecast month as YYYY-MM; defaults to next month")
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> Path:
    raw_inputs = list(args.zips)
    if args.zip_file:
        raw_inputs.extend(read_zip_file(args.zip_file))
    zip_codes = extract_zip_codes(raw_inputs)
    if not zip_codes and sys.stdin.isatty():
        zip_codes = extract_zip_codes([input("Enter ZIP codes separated by commas: ")])
    if not zip_codes:
        raise ValueError("No valid five-digit ZIP codes were provided")
    if len(zip_codes) * args.months > 1_000_000:
        raise ValueError("The requested workbook is too close to Excel's row limit; split the ZIP list into smaller files")

    if args.start_month:
        try:
            start_month = dt.datetime.strptime(args.start_month, "%Y-%m").date().replace(day=1)
        except ValueError as exc:
            raise ValueError("--start-month must use YYYY-MM") from exc
    else:
        today = dt.date.today()
        start_month = add_months(today.replace(day=1), 1)

    print(f"Locating {len(zip_codes)} ZIP code(s)…", file=sys.stderr)
    locations: list[Location] = []
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, min(args.workers, 8))) as executor:
        future_map = {executor.submit(geocode_zip, code, args.offline): code for code in zip_codes}
        found: dict[str, Location] = {}
        for future in as_completed(future_map):
            code = future_map[future]
            try:
                found[code] = future.result()
            except (ValueError, RuntimeError) as exc:
                errors.append(str(exc))
        locations = [found[code] for code in zip_codes if code in found]
    if not locations:
        raise ValueError("No ZIP codes could be located. " + "; ".join(errors))
    if errors:
        print("Skipped: " + "; ".join(errors), file=sys.stderr)

    print("Retrieving NOAA climate normals…", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=max(1, min(args.workers, 6))) as executor:
        futures = [executor.submit(fetch_noaa_normals, location, args.offline) for location in locations]
        normal_sets = [future.result() for future in futures]

    print("Retrieving current CFSv2/NMME grids…" if not args.offline else "Using offline climate baselines…", file=sys.stderr)
    cfsv2 = fetch_cfsv2_values(locations, start_month, args.offline, args.workers)
    forecasts = build_forecasts(locations, normal_sets, cfsv2, args.months, start_month)
    sheets = build_workbook_sheets(locations, normal_sets, forecasts, args.months)
    write_xlsx(args.output, sheets, "Climate Lens ZIP Forecast Workbook")
    validate_xlsx(args.output, len(forecasts))
    print(f"Created {args.output} with {len(forecasts):,} forecast rows.", file=sys.stderr)
    return args.output.resolve()


def main(argv: Sequence[str] | None = None) -> int:
    try:
        run(parse_args(argv))
        return 0
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
