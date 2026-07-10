import datetime as dt
import tempfile
import unittest
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

import forecast_spreadsheet as tool


class ForecastSpreadsheetTests(unittest.TestCase):
    def test_extract_zip_codes_preserves_leading_zeroes_and_deduplicates(self):
        self.assertEqual(
            tool.extract_zip_codes(["00501, 10001", "10001", "Seattle 98101"]),
            ["00501", "10001", "98101"],
        )

    def test_cpt_grid_parser_averages_ensemble_blocks(self):
        text = """xmlns:cpt=http://iri.columbia.edu/CPT/v10/
cpt:nfields=1
cpt:field=tmp2m, cpt:M=1, cpt:T=2026-08, cpt:nrow=2, cpt:ncol=3, cpt:row=Y, cpt:col=X, cpt:units=K, cpt:missing=-9999
    -100 -90 -80
30 280 281 282
40 283 284 285
cpt:field=tmp2m, cpt:M=2, cpt:T=2026-08, cpt:nrow=2, cpt:ncol=3, cpt:row=Y, cpt:col=X, cpt:units=K, cpt:missing=-9999
    -100 -90 -80
30 282 283 284
40 285 286 287
"""
        locations = [tool.Location("10001", "Test", "TS", 39.5, -79.5)]
        values, units = tool.parse_cpt_points(text, locations)
        self.assertEqual(units, "K")
        self.assertAlmostEqual(values[0], 286)

    def test_cfsv2_unit_conversions(self):
        self.assertAlmostEqual(tool._temperature_to_f(273.15, "K"), 32)
        self.assertAlmostEqual(tool._precipitation_to_inches(1, "mm/day", 2026, 4), 30 / 25.4)

    def test_offline_forecast_and_xlsx(self):
        location = tool.geocode_zip("10001", offline=True)
        normal_set = tool.fetch_noaa_normals(location, offline=True)
        forecasts = tool.build_forecasts(
            [location], [normal_set], {}, 12, dt.date(2026, 8, 1)
        )
        self.assertEqual(len(forecasts), 12)
        self.assertTrue(all(row.likely_low_f <= row.average_temp_f <= row.likely_high_f for row in forecasts))
        self.assertTrue(all(row.guidance.endswith("(not CFSv2)") for row in forecasts))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "forecast.xlsx"
            sheets = tool.build_workbook_sheets([location], [normal_set], forecasts, 12)
            tool.write_xlsx(path, sheets, "Test Forecast")
            tool.validate_xlsx(path, len(forecasts))
            with zipfile.ZipFile(path) as archive:
                for name in archive.namelist():
                    if name.endswith(".xml"):
                        ET.fromstring(archive.read(name))


if __name__ == "__main__":
    unittest.main()
