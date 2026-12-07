"""Regression tests for the Global Macro Desk feed; no network required."""
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "fetch_global_economics.py"
spec = importlib.util.spec_from_file_location("global_economics", SCRIPT)
f = importlib.util.module_from_spec(spec)
spec.loader.exec_module(f)


class GlobalEconomicsTests(unittest.TestCase):
    now = datetime(2026, 12, 7, tzinfo=timezone.utc)

    def get(self, url, params=None):
        if url == f.RBI_RELEASES:
            return '<a href=BS_PressReleaseDisplay.aspx?prid=64115>Other</a><a href=BS_PressReleaseDisplay.aspx?prid=64116>Monetary Policy Statement, Resolution of the Monetary Policy Committee December 2 to 4, 2026</a>'
        if url == f.RBI_RELEASES + "?prid=64116":
            return '<b>Date : Dec 04, 2026</b><p>Monetary Policy Decisions</p><p>The MPC voted to increase the policy repo rate under the liquidity adjustment facility by 50 bps to 6.00 per cent.</p><p>Growth and Inflation Outlook</p>'
        if url == f.RBI_HOME:
            return 'Government Securities Market 6.53% GS 2031 : 7.1720% 6.94% GS 2036 : 7.3019% # as on December 04, 2026 Capital Market'
        if url == f.BIS_CSV:
            return 'FREQ,REF_AREA,TIME_PERIOD,OBS_VALUE\nD,CN,2026-12-01,3\nD,XM,2026-12-01,2.5'
        if url == f.CPI_API:
            yr = params["year"]
            return json.dumps({"data":[{"year":yr,"month":"October","state":"All India","sector":"Combined","division":"CPI (General)","inflation":"6.09"}]})
        if url == f.GDP_API:
            return json.dumps({"data":[{"year":"2026-27","quarter":"Q2","indicator":"GDP Growth Rate","constant_price":"7.9"},{"year":"2026-27","quarter":"Q1","indicator":"GDP Growth Rate","constant_price":"7.8"}]})
        if url.startswith("https://fred."):
            ident = params["id"]
            return f"observation_date,{ident}\n2026-12-04,5.1\n2026-12-05,.\n2026-12-02,5\n2027-01-01,20"
        if url.startswith("https://api.worldbank."):
            code = url.rsplit("/", 1)[-1]
            return json.dumps([{},[{"indicator":{"id":code},"countryiso3code":"IND","date":"2025","value":7.1},
                {"indicator":{"id":code},"countryiso3code":"IND","date":"2024","value":6.2},
                {"indicator":{"id":code},"countryiso3code":"DEU","date":"2025","value":None}]])
        raise OSError("unrecognized fixture URL")

    def test_live_schema_and_provenance(self):
        out = f.build(self.get, {}, self.now)
        k = out["kpis"]
        self.assertEqual(k["rbi_repo"]["value"], 6)
        self.assertEqual(k["rbi_repo"]["date"], "2026-12-04")
        self.assertEqual(k["in_10y_yield"]["instrument"], "6.94% GS 2036")
        self.assertEqual(k["in_10y_yield"]["value"], 7.3019)
        self.assertEqual(k["india_gdp"]["period"], "Q2 FY 2026-27")
        self.assertEqual(k["india_cpi"]["date"], "2026-10")
        self.assertEqual(k["us_10y_yield"]["date"], "2026-12-04")
        self.assertEqual(k["us_10y_yield"]["delta"], 0.1)
        rows = {r["iso3"]: r for r in out["comparison"]}
        self.assertEqual(rows["IND"]["policy_rate"]["source"], "Reserve Bank of India")
        self.assertEqual(rows["DEU"]["policy_rate"]["value"], 2.5)
        self.assertEqual(rows["DEU"]["gdp_growth"]["status"], "unavailable")

    def test_partial_failure_and_recovery(self):
        old = f.build(self.get, {}, self.now)
        def broken_wb(url, params=None):
            if url.startswith("https://api.worldbank."):
                raise OSError("temporary outage")
            return self.get(url, params)
        out = f.build(broken_wb, old, self.now)
        previous = old["comparison"][0]["gdp_growth"]
        self.assertEqual(out["comparison"][0]["gdp_growth"], dict(previous, status="stale"))
        self.assertEqual(f.build(self.get, out, self.now)["comparison"][0]["gdp_growth"], previous)

    def test_existing_stamp_and_prevent_regression(self):
        old = f.build(self.get, {}, self.now)
        second = self.now.replace(hour=2)
        self.assertIs(f.build(self.get, old, second), old)
        newer = dict(old["kpis"]["india_cpi"], date="2026-11", value=6.8, status="ok")
        old["kpis"]["india_cpi"] = newer
        self.assertEqual(f.build(self.get, old, self.now)["kpis"]["india_cpi"], dict(newer, status="stale"))

    def test_no_fabricated_rbi_date_and_full_outage(self):
        self.assertIsNone(f.rbi_yield(lambda url: "Government Securities Market 6.94% GS 2036 : 7.3% Capital Market", self.now.date())["value"])
        def outage(*args):
            raise OSError("temporary outage")
        with self.assertRaisesRegex(RuntimeError, "retaining previous"):
            f.build(outage, {}, self.now)

    def test_mirror_write_is_reproducible(self):
        body = json.dumps(f.build(self.get, {}, self.now), ensure_ascii=False, allow_nan=False)
        with tempfile.TemporaryDirectory() as d:
            first, second = Path(d)/"data"/"one.json", Path(d)/"public"/"data"/"one.json"
            f.write_if_changed(first, body)
            f.write_if_changed(second, body)
            first_stamp = first.stat().st_mtime_ns
            f.write_if_changed(first, body)
            self.assertEqual(first.read_bytes(), second.read_bytes())
            self.assertEqual(first.stat().st_mtime_ns, first_stamp)


if __name__ == "__main__":
    unittest.main()
