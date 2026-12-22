"""Daily updater for the La Sal Mountains snow tracker.

Adds the latest complete days (America/Denver) to data.json:
  - Gold Basin SNOTEL (NRCS 1304:UT:SNTL, 10,070 ft / 3,069 m): snow depth, snow water
    equivalent, daily precipitation, temperature and snow density, from the NRCS
    AWDB REST API (no key needed). Values are converted to metric.
  - Pre-Laurel Peak wind station (LSL, 3,568 m / 11,706 ft): daily average wind, peak gust
    and speed-weighted direction from hourly readings. Tried first from MesoWest
    (University of Utah); if MesoWest has no usable data, from the US National
    Weather Service API, which carries the same station.
  - Reported avalanches in the Moab region from the Utah Avalanche Center's public list
    (utahavalanchecenter.org/avalanches/moab), with each one's details page.

Run by .github/workflows/update.yml every morning (Mountain time).
Safety: the script only appends contiguous days, refreshes Gold Basin values for the
last few days (NRCS sometimes revises them), and never invents numbers: anything it
can't get is left empty and retried on later runs.
"""
import datetime as dt
import html
import json
import math
import re
import sys
import time
import urllib.request
from zoneinfo import ZoneInfo

DEN = ZoneInfo("America/Denver")
UA = "LaSal-Snow tracker (github.com/bensontopher/LaSal-Snow)"
DATA = "data.json"
D16 = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
       "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]

AWDB = ("https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1/data?stationTriplets=1304:UT:SNTL"
        "&elements=WTEQ,SNWD,PRCP,TAVG,TMAX,TMIN,SNDN&duration=DAILY"
        "&beginDate={b}&endDate={e}&periodRef=END")
MESOWEST = ("https://mesowest.utah.edu/cgi-bin/droman/meso_table_mesodyn.cgi?stn=LSL&unit=1"
            "&time=LOCAL&order=1&year1={y}&month1={m}&day1={d}&hour1=00&hours=24&past=1")
NWS = "https://api.weather.gov/stations/LSL/observations?start={s}&end={e}"


def fetch(url, tries=3, accept=None):
    last = None
    for i in range(tries):
        try:
            h = {"User-Agent": UA}
            if accept:
                h["Accept"] = accept
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:
            last = e
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"Could not fetch {url}: {last}")


def r1(x):
    return None if x is None else round(x, 1)


def f_to_c(f):
    return None if f is None else round((f - 32) * 5 / 9, 1)


# ---------- Gold Basin (NRCS) ----------
def gold_basin(begin, end):
    j = json.loads(fetch(AWDB.format(b=begin, e=end)))
    if not j or "data" not in j[0]:
        raise RuntimeError("NRCS answer has no data")
    el = {}
    for e in j[0]["data"]:
        code = e["stationElement"]["elementCode"]
        unit = e["stationElement"].get("storedUnitCode")
        el[code] = ({v["date"][:10]: v.get("value") for v in e.get("values", [])}, unit)
    exp = {"SNWD": "in", "WTEQ": "in", "PRCP": "in", "TAVG": "degF", "TMAX": "degF", "TMIN": "degF"}
    for c, u in exp.items():
        if c in el and el[c][1] != u:
            raise RuntimeError(f"NRCS unit for {c} is {el[c][1]}, expected {u}")
    out = {}
    days = set()
    for c in el:
        days |= set(el[c][0])
    for d in days:
        g = lambda c: el.get(c, ({}, None))[0].get(d)
        sn, sw, pr = g("SNWD"), g("WTEQ"), g("PRCP")
        out[d] = dict(
            gb_depth_cm=None if sn is None else round(sn * 2.54, 1),
            gb_swe_mm=None if sw is None else round(sw * 25.4, 1),
            gb_prcp_mm=None if pr is None else round(pr * 25.4, 1),
            gb_tavg_c=f_to_c(g("TAVG")), gb_tmax_c=f_to_c(g("TMAX")), gb_tmin_c=f_to_c(g("TMIN")),
            gb_density_pct=g("SNDN"),
        )
    return out


# ---------- Pre-Laurel Peak wind ----------
def daily_wind(obs):
    """obs: list of (speed_kmh, gust_kmh or None, dir_deg or None). Needs >= 12 hours."""
    sp = [s for s, g, d in obs if s is not None and 0 <= s < 300]
    if len(sp) < 12:
        return None
    gs = [g for s, g, d in obs if g is not None and 0 <= g < 360]
    u = v = 0.0
    for s, g, d in obs:
        if s is not None and d is not None:
            u += s * math.sin(math.radians(d))
            v += s * math.cos(math.radians(d))
    return dict(
        lsl_wind_kmh=r1(sum(sp) / len(sp)),
        lsl_gust_kmh=r1(max(gs)) if gs else None,
        lsl_wdir_deg=float(round((math.degrees(math.atan2(u, v)) + 360) % 360)) if (u or v) else None,
        lsl_hours=float(len(sp)),
    )


def mesowest_day(day):
    """Hourly obs for one local day from the MesoWest legacy table (window ends next 0:00)."""
    nxt = day + dt.timedelta(days=1)
    page = fetch(MESOWEST.format(y=nxt.year, m=nxt.month, d=nxt.day))
    txt = re.sub(r"<[^>]+>", " ", page)
    m = re.search(r"Tabular Listing.*?to (\d+)/(\d+)/(\d+) (\d+):", txt, re.S)
    if not m:
        return None
    cur = dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)]
        rows.append(cells)
    hi = next((i for i, r in enumerate(rows) if r and r[0].startswith("Time")), None)
    if hi is None:
        return None
    hdr = [re.sub(r"\s+", " ", h) for h in rows[hi]]
    ix = lambda n: next(i for i, h in enumerate(hdr) if h.startswith(n))
    iS, iG, iD = ix("Wind Speed"), ix("Wind Gust"), ix("Wind Direction")
    obs, prev = [], None
    for r in rows[hi + 1:]:
        mm = re.match(r"^(\d+):(\d+)$", r[0] if r else "")
        if not mm or len(r) <= max(iS, iG, iD):
            continue
        h = int(mm.group(1))
        if prev is not None and h > prev:
            cur -= dt.timedelta(days=1)
        prev = h
        if cur != day:
            continue
        num = lambda c: float(c) if re.match(r"^-?\d+(\.\d+)?$", c) else None
        s, g = num(r[iS]), num(r[iG])
        d = D16.index(r[iD]) * 22.5 if r[iD] in D16 else None
        obs.append((None if s is None else s * 3.6, None if g is None else g * 3.6, d))
    return obs


def nws_day(day):
    s = dt.datetime.combine(day, dt.time(0), DEN).astimezone(dt.timezone.utc)
    e = s + dt.timedelta(days=1)
    f = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
    j = json.loads(fetch(NWS.format(s=f(s), e=f(e)), accept="application/geo+json"))
    obs = []
    for ft in j.get("features", []):
        p = ft["properties"]
        ws, wg, wd = p.get("windSpeed") or {}, p.get("windGust") or {}, p.get("windDirection") or {}
        if ws.get("unitCode") not in (None, "wmoUnit:km_h-1"):
            raise RuntimeError(f"NWS wind unit changed: {ws.get('unitCode')}")
        obs.append((ws.get("value"), wg.get("value"), wd.get("value")))
    return obs


def lsl_wind(day):
    try:
        w = daily_wind(mesowest_day(day) or [])
        if w and w["lsl_hours"] >= 18:
            w["lsl_src"] = "MesoWest"
            return w
    except Exception as e:
        print(f"{day}: MesoWest failed ({e}); trying NWS")
    try:
        w = daily_wind(nws_day(day))
        if w:
            w["lsl_src"] = "NWS"
            return w
    except Exception as e:
        print(f"{day}: NWS failed ({e})")
    return None


# ---------- Utah Avalanche Center: reported avalanches (Moab region) ----------
UAC = "https://utahavalanchecenter.org"
UAC_LIST = UAC + "/avalanches/moab"
SEASON_START = "2026-10-01"
DETAIL_FIELDS = {"Region": "area", "Elevation": "elevation", "Aspect": "aspect", "Avalanche Type": "type",
                 "Avalanche Problem": "problem", "Weak Layer": "weak_layer", "Vertical": "vertical"}


def _text(h):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h))).strip()


def uac_list(page):
    """Rows of the UAC Moab avalanche table: id, date, title, trigger, depth, width."""
    m = re.search(r"<table[^>]*>(.*?)</table>", page, re.S)
    if not m:
        raise RuntimeError("UAC avalanche table not found")
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(1), re.S):
        tds = re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)
        if len(tds) < 6:
            continue
        dm = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", _text(tds[0]))
        am = re.search(r'href="/avalanche/(\d+)"', tds[1])
        if not dm or not am:
            continue
        out.append(dict(id=am.group(1), date=f"{dm.group(3)}-{int(dm.group(1)):02d}-{int(dm.group(2)):02d}",
                        title=_text(tds[1]), trigger=_text(tds[3]), depth=_text(tds[4]), width=_text(tds[5])))
    return out


def uac_detail(page):
    out = {}
    for label, value in re.findall(r'<div class="field-label[^"]*">\s*(.*?)\s*</div>\s*<div[^>]*>(.*?)</div>', page, re.S):
        key = DETAIL_FIELDS.get(_text(label))
        if key:
            out[key] = _text(value)
    return out


def update_avalanches(data):
    """Refresh data['avalanches'] from UAC. Keeps what is stored if UAC can't be read."""
    stored = {a["id"]: a for a in data.get("avalanches", [])}
    try:
        rows = [r for r in uac_list(fetch(UAC_LIST)) if r["date"] >= SEASON_START]
    except Exception as e:
        print(f"UAC avalanches: could not read the list ({e}); keeping {len(stored)} stored")
        return False
    if not rows and stored:
        print("UAC avalanches: list came back empty; keeping stored list")
        return False
    new = []
    for r in rows:
        old = stored.get(r["id"], {})
        a = {**{k: "" for k in ["area", "elevation", "aspect", "type", "problem", "weak_layer", "vertical"]}, **old, **r}
        if r["id"] not in stored:
            try:
                a.update(uac_detail(fetch(f"{UAC}/avalanche/{r['id']}")))
            except Exception as e:
                print(f"UAC avalanche {r['id']}: details not read ({e})")
        new.append(a)
    # keep stored avalanches that dropped off page 1 of the list (older ones in a busy season)
    ids = {a["id"] for a in new}
    new += [a for a in stored.values() if a["id"] not in ids and a["date"] >= SEASON_START]
    new.sort(key=lambda a: (a["date"], a["id"]), reverse=True)
    if new != data.get("avalanches"):
        added = len(ids - set(stored))
        data["avalanches"] = new
        print(f"UAC avalanches: {len(new)} this season ({added} new)")
        return True
    return False


def main():
    data = json.load(open(DATA, encoding="utf-8"))
    rows = data["rows"]
    by_date = {r["date"]: r for r in rows}
    cols = list(rows[0].keys())

    today = dt.datetime.now(DEN).date()
    yesterday = today - dt.timedelta(days=1)
    last = dt.date.fromisoformat(rows[-1]["date"])
    start = last - dt.timedelta(days=3)
    days = [start + dt.timedelta(days=i) for i in range((yesterday - start).days + 1)]
    if not days:
        days = []

    gb = gold_basin(days[0].isoformat(), yesterday.isoformat()) if days else {}
    changed = []
    for d in days:
        k = d.isoformat()
        g = gb.get(k)
        if k not in by_date:
            if not g or g["gb_depth_cm"] is None or g["gb_tavg_c"] is None:
                print(f"{k}: Gold Basin daily values not published yet - skipped.")
                break
            row = {c: None for c in cols}
            row["date"] = k
            rows.append(row)
            by_date[k] = row
        row = by_date[k]
        before = dict(row)
        if g:  # refresh: NRCS sometimes revises the last few days
            for c, v in g.items():
                if v is not None:
                    row[c] = float(v)
        if row.get("lsl_wind_kmh") is None and (today - d).days <= 6:
            w = lsl_wind(d)
            if w:
                row.update({c: v for c, v in w.items()})
        if row != before:
            changed.append(k)

    av_changed = update_avalanches(data)
    if not changed and not av_changed:
        print("No new data.")
        return
    rows.sort(key=lambda r: r["date"])
    data["updated"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with open(DATA, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    for k in changed:
        r = by_date[k]
        print(f"{k}: Gold Basin depth {r['gb_depth_cm']} cm, SWE {r['gb_swe_mm']} mm, precip {r['gb_prcp_mm']} mm, "
              f"{r['gb_tavg_c']} °C | Pre-Laurel wind {r.get('lsl_wind_kmh')} km/h, gust {r.get('lsl_gust_kmh')} ({r.get('lsl_src')})")


if __name__ == "__main__":
    main()
