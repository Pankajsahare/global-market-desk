"""Build the public Sahare Wealth global macro JSON from attributed primary sources."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date, datetime, timedelta, timezone
from html import unescape
import io
import json
import math
from pathlib import Path
import re
import sys
import tempfile
from urllib.parse import urlencode
from urllib.request import Request, urlopen

COUNTRIES = (
    ("IND", "India", "IN"), ("USA", "United States", "US"),
    ("CHN", "China", "CN"), ("DEU", "Germany (euro-area policy rate)", "XM"),
    ("JPN", "Japan", "JP"), ("GBR", "United Kingdom", "GB"),
)
RBI = "https://www.rbi.org.in"
RBI_HOME = RBI + "/home.aspx"
RBI_RELEASES = RBI + "/Scripts/BS_PressReleaseDisplay.aspx"
BIS = "https://data.bis.org/topics/CBPOL"
BIS_CSV = "https://stats.bis.org/api/v1/data/BIS,WS_CBPOL,1.0/D.IN+US+CN+XM+JP+GB?lastNObservations=2&format=csv"
MOSPI = "https://api.mospi.gov.in"
CPI_API = MOSPI + "/api/cpi/getCPIData"
GDP_API = MOSPI + "/api/nas/getNASData"
MONTHS = ["January", "February", "March", "April", "May", "June",
          "July", "August", "September", "October", "November", "December"]
WB_INDICATORS = {"gdp_growth": "NY.GDP.MKTP.KD.ZG", "inflation": "FP.CPI.TOTL.ZG"}
POLICY_LABELS = {
    "IN": "RBI policy repo rate", "US": "Federal funds target (BIS series)",
    "CN": "1-year loan prime rate", "XM": "ECB main refinancing operations rate",
    "JP": "BoJ policy rate", "GB": "Bank of England Bank Rate",
}
# A date threshold is not an assumption that the reported policy changed.
MAX_AGE = {"daily": 10, "monthly": 58, "quarterly": 165, "annual": 760}
KPI_META = {
    "rbi_repo": ("RBI policy repo rate", "%", "daily", "Reserve Bank of India", RBI_RELEASES),
    "india_cpi": ("India CPI inflation (YoY)", "%", "monthly", "MoSPI (CPI, base 2024)", CPI_API),
    "india_gdp": ("India real GDP growth (YoY)", "%", "quarterly", "MoSPI (real GDP, base 2022–23)", GDP_API),
    "us_fed_rate": ("US effective federal funds rate", "%", "daily", "Federal Reserve Bank of New York via FRED", "https://fred.stlouisfed.org/series/DFF"),
    "us_10y_yield": ("US 10-year Treasury constant maturity yield", "%", "daily", "Federal Reserve Board via FRED", "https://fred.stlouisfed.org/series/DGS10"),
    "in_10y_yield": ("India 10-year benchmark G-Sec yield", "%", "daily", "RBI Market Trends", RBI_HOME),
    "usd_inr": ("USD/INR (reference series)", "INR per USD", "daily", "Federal Reserve Board via FRED", "https://fred.stlouisfed.org/series/DEXINUS"),
}
SOURCES = [
    {"name": "Reserve Bank of India", "url": RBI_HOME},
    {"name": "MoSPI eSankhyiki", "url": "https://esankhyiki.mospi.gov.in/"},
    {"name": "Bank for International Settlements", "url": BIS},
    {"name": "Federal Reserve Economic Data (FRED)", "url": "https://fred.stlouisfed.org/"},
    {"name": "World Bank World Development Indicators", "url": "https://data.worldbank.org/"},
]


def request(url: str, params: dict | None = None) -> str:
    if params:
        url += "?" + urlencode(params)
    req = Request(url, headers={"User-Agent": "SahareWealth-MacroDesk/1.0 (+https://www.advisor4u.in/)"})
    with urlopen(req, timeout=25) as response:
        raw = response.read(4_000_001)
    if len(raw) > 4_000_000:
        raise ValueError("source response exceeded size limit")
    return raw.decode("utf-8-sig", "replace")


def number(raw, minimum=-100.0, maximum=100.0):
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) and minimum <= value <= maximum else None


def metric(meta, date_value=None, value=None, delta=None, delta_date=None, **extra):
    label, unit, frequency, source, source_url = meta
    return dict(label=label, value=value, unit=unit, date=date_value, frequency=frequency,
                source=source, source_url=source_url, status="ok" if value is not None else "unavailable",
                delta=delta, delta_date=delta_date, **extra)


def period_end(period: str) -> date:
    if len(period) == 4:
        return date(int(period), 12, 31)
    if len(period) == 7:
        y, m = map(int, period.split("-"))
        return date(y + (m == 12), m % 12 + 1, 1) - timedelta(days=1)
    return date.fromisoformat(period)


def series(meta, observations, today, **extra):
    points = {}
    for period, value in observations:
        try:
            end = period_end(period)
        except (AttributeError, ValueError, TypeError):
            continue
        if value is not None and end <= today:
            points[period] = value
    if not points:
        return metric(meta)
    ordered = sorted(points, key=period_end)
    stamp = ordered[-1]
    previous = ordered[-2] if len(ordered) > 1 else None
    return metric(meta, stamp, round(points[stamp], 4),
                  round(points[stamp] - points[previous], 4) if previous else None,
                  previous, **extra)


def plain(html):
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1\s*>", " ", html, flags=re.I | re.S)
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", text)).split())


def fdate(text):
    value = text.strip().replace(".", "").replace("Sept ", "Sep ")
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def fred(get, today, key, series_id):
    cutoff = (today - timedelta(days=45)).isoformat()
    body = get("https://fred.stlouisfed.org/graph/fredgraph.csv",
               {"id": series_id, "cosd": cutoff})
    result = []
    for row in csv.DictReader(io.StringIO(body)):
        stamp = row.get("observation_date") or row.get("DATE")
        value = number(row.get(series_id), -10, 500 if series_id == "DEXINUS" else 35)
        result.append((stamp, value))
    return series(KPI_META[key], result, today)


def policy_meta(area):
    src = f"https://data.bis.org/topics/CBPOL/BIS%2CWS_CBPOL%2C1.0/D.{area}"
    return POLICY_LABELS[area], "%", "daily", "Bank for International Settlements", src


def policy_rates(get, today):
    rows = {area: [] for _, _, area in COUNTRIES}
    for row in csv.DictReader(io.StringIO(get(BIS_CSV))):
        area = row.get("REF_AREA")
        if area in rows and row.get("FREQ") == "D":
            rows[area].append((row.get("TIME_PERIOD"), number(row.get("OBS_VALUE"), -10, 35)))
    return {area: series(policy_meta(area), points, today) for area, points in rows.items()}


def wb(get, today, key):
    indicator = WB_INDICATORS[key]
    meta = ("Real GDP growth (annual)" if key == "gdp_growth" else "CPI inflation (annual)",
            "%", "annual", "World Bank World Development Indicators",
            "https://data.worldbank.org/indicator/" + indicator)
    countries = ";".join(code for code, _, _ in COUNTRIES)
    result = {code: [] for code, _, _ in COUNTRIES}
    url = f"https://api.worldbank.org/v2/country/{countries}/indicator/{indicator}"
    response = json.loads(get(url, {"format": "json", "mrnev": 2, "per_page": 100}))
    if not isinstance(response, list) or len(response) != 2 or not isinstance(response[1], list):
        raise ValueError("World Bank response did not contain observations")
    for row in response[1]:
        code = row.get("countryiso3code")
        if code in result and (row.get("indicator") or {}).get("id") == indicator:
            stamp = str(row.get("date") or "")
            if re.fullmatch(r"\d{4}", stamp):
                result[code].append((stamp, number(row.get("value"), -100, 500)))
    return {code: series(meta, points, today) for code, points in result.items()}


def india_cpi(get, today):
    result = []
    for year in (today.year, today.year - 1):
        try:
            data = json.loads(get(CPI_API, {"base_year": "2024", "series": "Current", "year": year,
                              "state_code": 1, "division_code": 0, "sector_code": 3,
                              "Format": "JSON", "limit": 50}))
        except (OSError, ValueError) as exc:
            print(f"WARN: MoSPI CPI {year}: {type(exc).__name__}", file=sys.stderr)
            continue
        for row in data.get("data") or []:
            if (row.get("state") == "All India" and row.get("sector") == "Combined"
                    and row.get("division") == "CPI (General)" and row.get("month") in MONTHS
                    and str(row.get("year")) == str(year)):
                stamp = f"{year}-{MONTHS.index(row['month']) + 1:02}"
                result.append((stamp, number(row.get("inflation"), -30, 80)))
    return series(KPI_META["india_cpi"], result, today)


def india_gdp(get, today):
    raw = json.loads(get(GDP_API, {"base_year": "2022-23", "series": "Current",
                         "frequency_code": "Quarterly", "indicator_code": 22, "limit": 100}))
    result, periods = [], {}
    for row in raw.get("data") or []:
        yr = re.fullmatch(r"(\d{4})-(\d{2})", str(row.get("year") or ""))
        q = str(row.get("quarter") or "")
        if not yr or q not in {"Q1", "Q2", "Q3", "Q4"} or row.get("indicator") != "GDP Growth Rate":
            continue
        start = int(yr[1])
        ends = {"Q1": f"{start}-06-30", "Q2": f"{start}-09-30", "Q3": f"{start}-12-31",
                "Q4": f"{start + 1}-03-31"}
        stamp = ends[q]
        result.append((stamp, number(row.get("constant_price"), -70, 75)))
        periods[stamp] = f"{q} FY {yr[1] + '-' + yr[2]}"
    out = series(KPI_META["india_gdp"], result, today)
    if out["date"]:
        out["period"] = periods[out["date"]]
    return out


def rbi_yield(get, today):
    text = plain(get(RBI_HOME))
    match = re.search(r"Government Securities Market(.{1,850}?)(?:Capital Market|$)", text, re.I)
    if not match:
        return metric(KPI_META["in_10y_yield"])
    block = match[1]
    stamp_match = re.search(r"\bas on ([A-Za-z.]+ \d{1,2}, \d{4})", block, re.I)
    stamp = fdate(stamp_match[1]) if stamp_match else None
    if not stamp or date.fromisoformat(stamp) > today:
        return metric(KPI_META["in_10y_yield"])
    target = date.fromisoformat(stamp).year + 10
    bonds = [(abs(int(year) - target), coupon, year, value)
             for coupon, year, value in re.findall(r"(\d+(?:\.\d+)?)\s*%\s+GS\s+(\d{4})\s*:\s*(\d+(?:\.\d+)?)\s*%", block, re.I)]
    if not bonds or min(bonds)[0] > 1:
        return metric(KPI_META["in_10y_yield"])
    gap, coupon, year, raw = min(bonds)
    return series(KPI_META["in_10y_yield"], [(stamp, number(raw, 0, 35))], today,
                  instrument=f"{coupon}% GS {year}", note="RBI quoted benchmark bond nearest 10-year maturity; not a constant-maturity series.")


def repo_decision(p):
    text = plain(p)
    stamp = re.search(r"\bDate\s*:\s*([A-Za-z.]+ \d{1,2}, \d{4})", text, re.I)
    section = re.search(r"Monetary Policy Decisions(.{1,4300}?)(?:Growth and Inflation Outlook|Assessment of Growth|$)", text, re.I)
    if not stamp or not section:
        return None
    value = re.search(r"\b(?:increase|raise|reduce|lower|cut|keep|retain|maintain)\b.{0,25}\bpolicy repo rate\b.{0,165}?\b(?:to|at)\s+(\d+(?:\.\d+)?)\s*(?:per\s*cent|%)", section[1], re.I)
    day = fdate(stamp[1])
    return (day, number(value[1], 0, 35)) if value and day else None


def rbi_repo(get, today):
    body = get(RBI_RELEASES)
    # Only an RBI resolution link, not minutes, news or variable-rate auctions.
    rx = re.compile(r"<a[^>]+\bhref\s*=\s*['\"]?(?:[^>'\"\s]*/)?BS_PressReleaseDisplay\.aspx\?prid=(\d{4,9})['\"]?[^>]*>([^<]{10,500})</a>", re.I)
    ids = []
    for release_id, title in rx.findall(body):
        if re.search(r"resolution of the monetary policy committee", unescape(title), re.I) and release_id not in ids:
            ids.append(release_id)
    if not ids:
        raise ValueError("RBI policy resolution link not found")
    newest = max(ids, key=int)
    chosen = RBI_RELEASES + "?prid=" + newest
    parsed = repo_decision(get(chosen))
    if not parsed or parsed[1] is None:
        raise ValueError("could not parse the latest RBI decision")
    day, value = parsed
    # Report an official change only when the decision specifically states it.
    release = KPI_META["rbi_repo"]
    return series((*release[:4], chosen), [(day, value)], today, note="Latest RBI MPC decision date, not the date the feed was fetched.")


def retained(new, previous, today, key=""):
    if previous and previous.get("value") is not None:
        old_date = previous.get("date")
        try:
            if new["value"] is None or period_end(old_date) > period_end(new["date"]):
                return {**previous, "status": "stale"}
        except (ValueError, TypeError):
            pass
    if new["value"] is not None:
        age = (today - period_end(new["date"])).days
        # RBI repo observation is a decision date with no change between MPC meetings.
        limit = 100 if key == "rbi_repo" else MAX_AGE[new["frequency"]]
        if age > limit:
            new = {**new, "status": "stale"}
        if (previous and previous.get("date") and previous["date"] < new["date"]
                and previous.get("value") is not None and new.get("delta") is None
                and previous.get("source") == new.get("source")
                and previous.get("instrument") == new.get("instrument")):
            new = {**new, "delta": round(new["value"] - previous["value"], 4), "delta_date": previous["date"]}
        elif (previous and previous.get("date") == new["date"] and previous.get("value") == new["value"]
                and new.get("delta") is None and previous.get("delta") is not None
                and previous.get("source") == new.get("source") and previous.get("instrument") == new.get("instrument")):
            new = {**new, "delta": previous["delta"], "delta_date": previous.get("delta_date")}
    return new


def build(get, old, now):
    today = now.date()
    if old.get("schema_version") != 1:
        old = {}
    jobs = {
        "rbi_repo": lambda: rbi_repo(get, today),
        "india_cpi": lambda: india_cpi(get, today),
        "india_gdp": lambda: india_gdp(get, today),
        "us_fed_rate": lambda: fred(get, today, "us_fed_rate", "DFF"),
        "us_10y_yield": lambda: fred(get, today, "us_10y_yield", "DGS10"),
        "in_10y_yield": lambda: rbi_yield(get, today),
        "usd_inr": lambda: fred(get, today, "usd_inr", "DEXINUS"),
        "policy_rate": lambda: policy_rates(get, today),
        "gdp_growth": lambda: wb(get, today, "gdp_growth"),
        "inflation": lambda: wb(get, today, "inflation"),
    }
    fetched = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        pending = {key: pool.submit(job) for key, job in jobs.items()}
        for key, task in pending.items():
            try:
                fetched[key] = task.result()
            except (OSError, TypeError, ValueError, KeyError) as exc:
                print(f"WARN: {key}: {type(exc).__name__}: {exc}", file=sys.stderr)
    if not any(isinstance(item, dict) and (item.get("value") is not None or
               any(isinstance(v, dict) and v.get("value") is not None for v in item.values()))
               for item in fetched.values()):
        raise RuntimeError("No source returned a verified observation; retaining previous files")
    prior_kpis = old.get("kpis") or {}
    kpis = {key: retained(fetched.get(key) or metric(meta), prior_kpis.get(key), today, key)
            for key, meta in KPI_META.items()}
    prior_rows = {row["iso3"]: row for row in old.get("comparison", [])}
    comparison = []
    for iso3, name, area in COUNTRIES:
        previous = prior_rows.get(iso3) or {}
        baseline = dict(iso3=iso3, country=name)
        for key in ("policy_rate", "gdp_growth", "inflation"):
            if key == "policy_rate":
                current = (kpis["rbi_repo"] if iso3 == "IND" and kpis["rbi_repo"]["value"] is not None
                           else (fetched.get(key) or {}).get(area) or metric(policy_meta(area)))
            else:
                current = (fetched.get(key) or {}).get(iso3)
                if current is None:
                    indicator = WB_INDICATORS[key]
                    name_label = "Real GDP growth (annual)" if key == "gdp_growth" else "CPI inflation (annual)"
                    current = metric((name_label, "%", "annual", "World Bank World Development Indicators",
                                      "https://data.worldbank.org/indicator/" + indicator))
            baseline[key] = retained(current, previous.get(key), today, "rbi_repo" if area == "IN" and key == "policy_rate" and current["source"] == "Reserve Bank of India" else "")
        comparison.append(baseline)
    payload = dict(schema_version=1, kpis=kpis, comparison=comparison, sources=SOURCES)
    if {k: v for k, v in old.items() if k != "updated_at"} == payload and old.get("updated_at"):
        return old
    return dict(updated_at=now.strftime("%Y-%m-%dT%H:%M:%SZ"), **payload)


def read_existing(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_if_changed(path, body):
    if path.exists() and path.read_text(encoding="utf-8") == body:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as handle:
        handle.write(body)
        tmp = Path(handle.name)
    try:
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("data/global-economics.json"))
    parser.add_argument("--public-mirror", type=Path, default=Path("public/data/global-economics.json"))
    args = parser.parse_args()
    try:
        payload = build(request, read_existing(args.output), datetime.now(timezone.utc))
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    body = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    write_if_changed(args.output, body)
    write_if_changed(args.public_mirror, body)
    print("Global economics feed verified; output unchanged if observations are unchanged.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
