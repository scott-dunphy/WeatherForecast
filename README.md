# Climate Lens

Climate Lens is a dependency-free HTML/CSS/JavaScript prototype for exploring 12–24 month climate tendencies by U.S. ZIP code.

It also includes a dependency-free Python command-line tool that turns a list of ZIP codes into a formatted Excel workbook.

## Python ZIP-to-spreadsheet tool

Pass ZIPs directly:

```bash
python3 forecast_spreadsheet.py \
  --zips 10001 30301 60601 98101 \
  --months 24 \
  --output outputs/zip_climate_forecast.xlsx
```

Or use a text/CSV file containing ZIP codes:

```bash
python3 forecast_spreadsheet.py \
  --zip-file sample_zips.txt \
  --months 18 \
  --output outputs/zip_climate_forecast.xlsx
```

If you omit both `--zips` and `--zip-file`, the tool prompts for a comma-separated list. It requires Python 3.10+ and no `pip` packages.

For a no-network demonstration using the bundled common ZIP centroids and analytical fallbacks:

```bash
python3 forecast_spreadsheet.py \
  --zip-file sample_zips.txt \
  --offline \
  --output outputs/sample_zip_climate_forecast.xlsx
```

The workbook contains `Summary`, `Forecasts`, `Locations`, and `Sources & Method` sheets. A row is labeled `CFSv2/NMME grid guidance` only when the tool retrieved a published CFSv2 grid value for that target month. All other rows are explicitly labeled `Climatology extension (not CFSv2)`.

Run the tests with:

```bash
python3 -m unittest discover -s tests -v
```

## Run it

Browser security rules block some data requests when opening `index.html` directly. Serve the folder locally instead:

```bash
python3 -m http.server 8080
```

Then open `http://localhost:8080`.

## Data path

1. ZIP codes are converted to coordinates with the public Zippopotam.us endpoint.
2. The app requests nearby NOAA NCEI 1991–2020 monthly station normals through the NCEI Access Data Service.
3. It attempts to read NOAA Climate Prediction Center seasonal outlook polygons (KML) for temperature and precipitation.
4. CPC categorical probabilities are converted to small monthly anomalies, blended across overlapping three-month outlooks, and damped with lead time.
5. Uncertainty widens each month. Past the useful model window, anomalies fade toward the local climate normal.

If NCEI or CPC rejects a browser request, an explicit “Offline fallback” badge appears. The fallback is a conservative analytical climate baseline and a small, decaying anomaly—not live NOAA guidance. This keeps the interface demonstrable without misrepresenting the data source.

## Important limitation

CFSv2 and CPC products describe broad monthly or seasonal climate tendencies, not exact ZIP-code weather. The output is suitable for interface prototyping and high-level planning only. It is not an official NOAA forecast and must not be used for safety-critical decisions.
