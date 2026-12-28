"""Daily updater for the La Sal Mountains snow tracker.

Adds the latest complete days (America/Denver) to data.json:
  - Gold Basin SNOTEL (NRCS 1304:UT:SNTL, 10,070 ft / 3,069 m): snow depth, snow water
    equivalent, daily precipitation, temperature and snow density, from the NRCS
    AWDB REST API (no key needed). Values are converted to metric.
  - Pre-Laurel Peak wind station (LSL, 3,568 m / 11,706 ft): daily average wind, peak gust
    and speed-weighted direction from hourly readings. Tried first from MesoWest
    (University of Utah); if MesoWest has no usable data, from the US National
    Weather Service API, which carries the same station.
  - Gold Basin weather station GOLDB (Friends of the La Sal Avalanche Center): the day's lowest snow surface
    temperature and lowest dew point, from MesoWest, or the dew point from the NWS API if MesoWest has none.
  - Reported avalanches in the Moab region from the Utah Avalanche Center's public list
    (utahavalanchecenter.org/avalanches/moab), with each one's details page.
  - Daily avalanche danger above, near and below treeline, read from the danger rose on each
    day's UAC Moab forecast (the highest rating among the 8 aspects in each band).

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


BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36 LaSal-Snow-tracker"


_MW_DOWN = []   # set after the first MesoWest failure in a run, so later days don't wait on it again (MesoWest's legacy
                # tables end Dec 31, 2026; the NWS feed below is the fallback)


def fetch(url, tries=3, accept=None):
    mw = "mesowest.utah.edu" in url
    if mw and _MW_DOWN:
        raise RuntimeError("MesoWest unreachable earlier in this run")
    last = None
    for i in range(tries):
        try:
            h = {"User-Agent": BROWSER_UA if "mesowest.utah.edu" in url else UA}
            if accept:
                h["Accept"] = accept
            with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60) as r:
                return r.read().decode("utf-8", errors="replace")
        except Exception as e:
            last = e
            time.sleep(5 * (i + 1))
    if mw:
        _MW_DOWN.append(str(last))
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
        print(f"{day}: MesoWest LSL page had no table ({len(page)} chars: {' '.join(txt.split())[:160]!r})")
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


# ---------- Gold Basin weather station (GOLDB): snow surface temperature and dew point ----------
# GOLDB is a separate station beside the SNOTEL site (Friends of the La Sal Avalanche Center / UAC). It measures the snow
# surface temperature with an infrared sensor, plus dew point. The page uses the day's lowest surface temperature for its
# faceting index, or the day's lowest dew point when the surface reading isn't available.
GOLDB_MW = ("https://mesowest.utah.edu/cgi-bin/droman/meso_table_mesodyn.cgi?stn=GOLDB&unit=1"
            "&time=LOCAL&order=1&year1={y}&month1={m}&day1={d}&hour1=00&hours=24&past=1")
GOLDB_NWS = "https://api.weather.gov/stations/GOLDB/observations?start={s}&end={e}"


_GOLDB_CACHE = {}


def goldb_mesowest(day):
    """Hourly (dew point, surface temp, air temp, hour) in deg C for one local day from MesoWest's table (cached)."""
    if day not in _GOLDB_CACHE:
        _GOLDB_CACHE[day] = _goldb_mesowest(day)
    return _GOLDB_CACHE[day]


def _goldb_mesowest(day):
    nxt = day + dt.timedelta(days=1)
    page = fetch(GOLDB_MW.format(y=nxt.year, m=nxt.month, d=nxt.day))
    txt = re.sub(r"<[^>]+>", " ", page)
    m = re.search(r"Tabular Listing.*?to (\d+)/(\d+)/(\d+) (\d+):", txt, re.S)
    if not m:
        print(f"{day}: MesoWest GOLDB page had no table ({len(page)} chars: {' '.join(txt.split())[:160]!r})")
        return []
    cur = dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2)))
    rows = [[html.unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S)]
            for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S)]
    hi = next((i for i, r in enumerate(rows) if r and r[0].startswith("Time")), None)
    if hi is None:
        return []
    hdr = [re.sub(r"\s+", " ", h) for h in rows[hi]]
    if not any("C" in h for h in hdr if h.startswith("Dew Point")):
        raise RuntimeError("GOLDB table is not in deg C")
    iD = next((i for i, h in enumerate(hdr) if h.startswith("Dew Point")), None)
    iS = next((i for i, h in enumerate(hdr) if h.startswith("Surface Temp")), None)
    iT = next((i for i, h in enumerate(hdr) if h.startswith("Temperature")), None)
    num = lambda c: float(c) if re.match(r"^-?\d+(\.\d+)?$", c) else None
    out, prev = [], None
    for r in rows[hi + 1:]:
        mm = re.match(r"^(\d+):(\d+)$", r[0] if r else "")
        if not mm:
            continue
        h = int(mm.group(1))
        if prev is not None and h > prev:
            cur -= dt.timedelta(days=1)
        prev = h
        if cur == day:
            out.append((num(r[iD]) if iD is not None and iD < len(r) else None,
                        num(r[iS]) if iS is not None and iS < len(r) else None,
                        num(r[iT]) if iT is not None and iT < len(r) else None, h))
    return out


_GOLDB_NWS_CACHE = {}


def goldb_nws_hourly(day):
    """Hourly (dew point, None, air temp, local hour) in deg C for one local day from the National Weather Service API
    (cached). The NWS feed has no snow surface temperature, so the near-surface model estimates it from these."""
    if day in _GOLDB_NWS_CACHE:
        return _GOLDB_NWS_CACHE[day]
    s = dt.datetime.combine(day, dt.time(0), DEN).astimezone(dt.timezone.utc)
    e = s + dt.timedelta(days=1)
    f = lambda t: t.strftime("%Y-%m-%dT%H:%M:%SZ")
    j = json.loads(fetch(GOLDB_NWS.format(s=f(s), e=f(e)), accept="application/geo+json"))
    out = {}
    for ft in j.get("features", []):
        p = ft["properties"]
        dp, ta = p.get("dewpoint") or {}, p.get("temperature") or {}
        for v in (dp, ta):
            if v.get("unitCode") not in (None, "wmoUnit:degC"):
                raise RuntimeError(f"NWS temperature unit changed: {v.get('unitCode')}")
        t = dt.datetime.fromisoformat(p["timestamp"]).astimezone(DEN)
        if t.date() != day:
            continue
        if t.hour not in out or t.minute == 0:   # one reading per hour, preferring the top of the hour
            out[t.hour] = (dp.get("value"), None, ta.get("value"), t.hour)
    _GOLDB_NWS_CACHE[day] = [out[h] for h in sorted(out)]
    return _GOLDB_NWS_CACHE[day]


def goldb_nws(day):
    """Hourly dew points in deg C for one local day from the National Weather Service API."""
    return [o[0] for o in goldb_nws_hourly(day) if o[0] is not None]


def goldb_day(day):
    """{'goldb_tsfc_min_c', 'goldb_td_min_c'} for one day, or None if neither source has enough readings."""
    res = {}
    try:
        obs = goldb_mesowest(day)
        sfc = [o[1] for o in obs if o[1] is not None and -60 < o[1] < 40]
        dew = [o[0] for o in obs if o[0] is not None and -60 < o[0] < 40]
        if len(sfc) >= 12:
            res["goldb_tsfc_min_c"] = round(min(sfc), 1)
        if len(dew) >= 12:
            res["goldb_td_min_c"] = round(min(dew), 1)
    except Exception as e:
        print(f"{day}: GOLDB MesoWest failed ({e}); trying NWS for dew point")
    if "goldb_td_min_c" not in res:
        try:
            dew = [d for d in goldb_nws(day) if -60 < d < 40]
            if len(dew) >= 8:
                res["goldb_td_min_c"] = round(min(dew), 1)
        except Exception as e:
            print(f"{day}: GOLDB NWS failed ({e})")
    return res or None



# ---------- Near-surface faceting model ----------
# The bulk faceting index spreads the cold evenly through the whole snowpack, so it misses the strong gradients that build
# in the top few centimetres on clear, cold nights. This model works out the temperature in each centimetre of the
# snowpack hour by hour: 1-D heat conduction (implicit, 1 cm layers, 10-minute steps) driven at the top by the measured
# GOLDB snow surface temperature (capped at 0 C) with the ground at 0 C. Depth and snow water come from the Gold Basin
# SNOTEL; a rise in depth is added on top as new snow with its own density, and settling compresses all layers. Thermal
# conductivity from density after Sturm et al. (1997). Each hour the gradient over the top 10 cm is compared with the same
# temperature-dependent critical gradient as the bulk index (1 C per 10 cm at 0 C, plus 1 for every 5 C colder).
# Hours with no surface reading are estimated from GOLDB air temperature and dew point (fitted on this station's data).
# A day with 5 cm or more of new snow buries the surface; if the surface had 12 or more faceting hours since the last
# such snowfall, it is recorded as a buried faceted layer.
NSF_C_ICE = 2090.0
NSF_BURY_CM = 5.0
NSF_MIN_HOURS = 12


def nsf_k(rho):
    r = rho / 1000.0
    return 0.023 + 0.234 * r if r < 0.156 else 0.138 - 1.01 * r + 3.233 * r * r


def nsf_crit(tm):
    return 1 - min(tm, 0.0) / 5.0


def nsf_est_sfc(air, dew, hour):
    night = 1.0 if (hour >= 18 or hour <= 7) else 0.0
    return -1.96 + 0.55 * dew + 0.74 * air - 1.01 * night


def nsf_hours(obs, last, min_hours=12):
    """24 hourly surface temps (C) for a day from GOLDB rows (dew, sfc, air, hour); gaps filled.
    Returns (temps, n_estimated) or (None, 0) if fewer than 12 hours have a reading or an estimate."""
    vals, est = [None] * 24, 0
    for dew, sfc, air, h in obs:
        if not 0 <= h < 24:
            continue
        if sfc is not None and -60 < sfc < 40:
            vals[h] = sfc
        elif vals[h] is None and air is not None and dew is not None and -60 < air < 40 and -60 < dew < 40:
            vals[h] = ("e", nsf_est_sfc(air, dew, h))
    have = [i for i, v in enumerate(vals) if v is not None]
    if len(have) < min_hours:
        return None, 0
    out = []
    for i, v in enumerate(vals):
        if isinstance(v, tuple):
            est += 1
            out.append(v[1])
        else:
            out.append(v)
    # fill gaps: linear between known hours; before the first, from the previous day's last hour; after the last, hold
    known = [(i, v) for i, v in enumerate(out) if v is not None]
    for i in range(24):
        if out[i] is None:
            prev = next(((j, v) for j, v in reversed(known) if j < i), None)
            nxt = next(((j, v) for j, v in known if j > i), None)
            if prev and nxt:
                out[i] = prev[1] + (nxt[1] - prev[1]) * (i - prev[0]) / (nxt[0] - prev[0])
            elif nxt:
                out[i] = nxt[1] if last is None else last + (nxt[1] - last) * (i + 1) / (nxt[0] + 1)
            else:
                out[i] = prev[1]
    return [min(0.0, t) for t in out], est


def nsf_day(st, day, depth_cm, swe_mm, temps, est=0):
    """Advance the model state by one day. st: dict (or None to start). temps: 24 hourly surface temps or None (no data:
    geometry is updated, temperatures held). Returns (state, metrics or None)."""
    H = (depth_cm or 0) / 100.0
    if H < 0.05:
        return {"date": day.isoformat(), "H": H, "layers": [], "T": [], "ts": None, "acc": 0, "since": None,
                "buried": (st or {}).get("buried", [])}, None
    st = dict(st or {})
    layers = [list(l) for l in st.get("layers") or []]
    T = list(st.get("T") or [])
    oldH = st.get("H") or 0.0
    ts_last = st.get("ts")
    buried = list(st.get("buried") or [])
    acc, since = st.get("acc", 0), st.get("since")
    new_cm = (H - oldH) * 100 if layers else 0.0
    # burial of the old surface
    if layers and new_cm >= NSF_BURY_CM:
        if acc >= NSF_MIN_HOURS:
            buried.append({"buried": day.isoformat(), "formed_from": since, "facet_hours": int(acc),
                           "new_snow_cm": round(new_cm, 1)})
        acc, since = 0, None
    # layers
    if not layers:
        rho0 = swe_mm / H if swe_mm else 250.0
        layers = [[H, max(80.0, min(450.0, rho0))]]
    else:
        tot = sum(l[0] for l in layers)
        dH = H - tot
        if dH > 0.005:
            mass = sum(l[0] * l[1] for l in layers)
            dswe = max(0.0, swe_mm - mass) if swe_mm else dH * 100
            layers.insert(0, [dH, max(50.0, min(300.0, dswe / dH))])
        elif dH < -0.005:
            f = H / tot
            layers = [[l[0] * f, l[1] / f] for l in layers]
    if swe_mm:
        mass = sum(l[0] * l[1] for l in layers)
        if mass > 0:
            g = swe_mm / mass
            layers = [[l[0], max(50.0, min(550.0, l[1] * g))] for l in layers]
    # merge thin layers so the list stays short (keeps the top 3 as they are)
    while len(layers) > 40:
        i = min(range(3, len(layers) - 1), key=lambda j: layers[j][0] + layers[j + 1][0])
        a, b = layers[i], layers[i + 1]
        th = a[0] + b[0]
        layers[i:i + 2] = [[th, (a[0] * a[1] + b[0] * b[1]) / th]]
    # grid
    n = max(5, int(round(H / 0.01)))
    hz = H / n
    z = [(i + 0.5) * hz for i in range(n)]
    edges, e = [], 0.0
    for l in layers:
        e += l[0]
        edges.append(e)
    rho = []
    for zz in z:
        j = next((k for k, ed in enumerate(edges) if zz < ed), len(layers) - 1)
        rho.append(layers[j][1])
    k = [nsf_k(r) for r in rho]
    ts0 = ts_last if ts_last is not None else (temps[0] if temps else -5.0)
    if not T:
        T = [ts0 * (1 - zz / H) for zz in z]
    else:
        m = len(T)
        oz = [(i + 0.5) * oldH / m for i in range(m)]

        def interp(x):
            if x <= oz[0]:
                return T[0]
            if x >= oz[-1]:
                return T[-1]
            i = min(int(x / (oldH / m) - 0.5), m - 2)
            w = (x - oz[i]) / (oz[i + 1] - oz[i])
            return T[i] + (T[i + 1] - T[i]) * w
        if H > oldH + 0.005:
            top = H - oldH
            T = [ts0 if zz < top else interp(zz - top) for zz in z]
        else:
            T = [interp(zz * oldH / H) for zz in z]
    if temps is None:
        st.update(date=day.isoformat(), H=H, layers=[[round(a, 4), round(b, 1)] for a, b in layers],
                  T=[round(t, 2) for t in T], acc=acc, since=since, buried=buried)
        return st, None
    sub, dt_ = 6, 600.0
    cap = [r * NSF_C_ICE * hz / dt_ for r in rho]
    kint = [2 * k[i] * k[i + 1] / (k[i] + k[i + 1]) / hz for i in range(n - 1)]
    a_top, a_bot = 2 * k[0] / hz, 2 * k[-1] / hz
    Bc = [cap[i] + (kint[i] if i < n - 1 else 0) + (kint[i - 1] if i > 0 else 0) for i in range(n)]
    Bc[0] += a_top
    Bc[-1] += a_bot
    prev = ts0
    hours10, r10max, g10max = 0, None, None
    for h in range(24):
        for s in range(sub):
            Ts = prev + (temps[h] - prev) * (s + 1) / sub
            D = [cap[i] * T[i] for i in range(n)]
            D[0] += a_top * Ts
            cp, dp = [0.0] * n, [0.0] * n
            cp[0] = -kint[0] / Bc[0] if n > 1 else 0.0
            dp[0] = D[0] / Bc[0]
            for i in range(1, n):
                A = -kint[i - 1]
                mm = Bc[i] - A * cp[i - 1]
                cp[i] = (-kint[i] / mm) if i < n - 1 else 0.0
                dp[i] = (D[i] - A * dp[i - 1]) / mm
            T[-1] = dp[-1]
            for i in range(n - 2, -1, -1):
                T[i] = dp[i] - cp[i] * T[i + 1]
            T = [min(0.0, t) for t in T]
        prev = temps[h]
        Ts = temps[h]
        if H >= 0.12:
            x = 0.10
            i = min(int(x / hz - 0.5), n - 2)
            T10 = T[i] + (T[i + 1] - T[i]) * (x - z[i]) / hz
            g = (T10 - Ts)  # C per 10 cm (positive: warmer below)
            r = g / nsf_crit((T10 + Ts) / 2)
            g10max = g if g10max is None else max(g10max, g)
            r10max = r if r10max is None else max(r10max, r)
            if r > 1:
                hours10 += 1
    if hours10 and since is None:
        since = day.isoformat()
    acc += hours10
    st.update(date=day.isoformat(), H=H, layers=[[round(a, 4), round(b, 1)] for a, b in layers],
              T=[round(t, 2) for t in T], ts=round(temps[-1], 2), acc=acc, since=since, buried=buried)
    met = None
    if g10max is not None:
        met = {"nsf_h10": hours10, "nsf_r10": round(r10max, 2), "nsf_g10": round(g10max, 1), "nsf_acc": int(acc),
               "nsf_est": est}
    return st, met


def update_nsf(data, rows, today):
    """Run the near-surface model forward from its saved state through the latest row. Returns True if anything changed."""
    st = data.get("nsf")
    if not st:
        print("No near-surface model state yet; skipped.")
        return False
    last = dt.date.fromisoformat(st["date"])
    changed = False
    for r in rows:
        d = dt.date.fromisoformat(r["date"])
        if d <= last:
            continue
        if r.get("gb_depth_cm") is None:
            break
        temps, est = None, 0
        try:
            temps, est = nsf_hours(goldb_mesowest(d), st.get("ts"))
        except Exception as e:
            print(f"{d}: GOLDB MesoWest hourly not reachable for the near-surface model ({e}); trying NWS")
        if temps is None:
            # NWS carries GOLDB air temperature and dew point but not the surface sensor, usually 10-18 hours a day,
            # so every hour is estimated and gaps are filled between readings
            try:
                temps, est = nsf_hours(goldb_nws_hourly(d), st.get("ts"), min_hours=8)
                if temps is not None:
                    print(f"{d}: near-surface model using NWS air temperature and dew point (surface estimated)")
            except Exception as e:
                print(f"{d}: GOLDB NWS hourly not reachable for the near-surface model ({e})")
        if temps is None and (today - d).days <= 6:
            print(f"{d}: not enough GOLDB hourly readings yet; near-surface model will catch up next run")
            break
        st, met = nsf_day(st, d, r["gb_depth_cm"], r.get("gb_swe_mm"), temps, est)
        for c in ("nsf_h10", "nsf_r10", "nsf_g10", "nsf_acc", "nsf_est"):
            r[c] = met[c] if met else None
        print(f"{d}: near-surface faceting {met}")
        changed = True
    data["nsf"] = st
    return changed


# ---------- Utah Avalanche Center: reported avalanches (Moab region) ----------
UAC = "https://utahavalanchecenter.org"
UAC_LIST = UAC + "/avalanches/moab"
SEASON_START = "2026-10-01"
DETAIL_FIELDS = {"Region": "area", "Elevation": "elevation", "Aspect": "aspect", "Avalanche Type": "type",
                 "Avalanche Problem": "problem", "Weak Layer": "weak_layer", "Vertical": "vertical",
                 "Comments": "comments"}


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


def add_locations(avs):
    """Map location (lat, lng) of each avalanche from the feed behind UAC's Observations Explorer map.
    The report pages don't show it. 0, 0 in the feed means no location was given."""
    today = dt.datetime.now(DEN).date().isoformat()
    try:
        feed = json.loads(fetch(f"{UAC}/api/v2/avalanches?start_date={SEASON_START}&end_date={today}&s="))
    except Exception as e:
        print(f"UAC avalanche locations: not read ({e}); keeping stored ones")
        return
    loc = {str(f.get("id")): f for f in feed}
    for a in avs:
        f = loc.get(str(a["id"]))
        if not f:
            continue
        try:
            lat, lng = float(f.get("lat") or 0), float(f.get("lng") or 0)
        except (TypeError, ValueError):
            continue
        if abs(lat) > 1 and abs(lng) > 1:
            a["lat"], a["lng"] = round(lat, 6), round(lng, 6)
        else:
            a.pop("lat", None); a.pop("lng", None)


ATLAS = "atlas.json"  # La Sal Avalanche Atlas 2.0 path outlines (CalTopo map KGJSVA8)


def _in_ring(x, y, ring):
    inside = False
    for i in range(len(ring)):
        x1, y1 = ring[i]
        x2, y2 = ring[i - 1]
        if (y1 > y) != (y2 > y) and x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
            inside = not inside
    return inside


def add_paths(avs):
    """Name the atlas path each located avalanche falls in. If it falls in none, the nearest path
    within 150 m is given with path_near set."""
    try:
        feats = json.load(open(ATLAS, encoding="utf-8"))["features"]
    except Exception as e:
        print(f"Atlas not read ({e}); avalanche paths not matched")
        return
    kx = math.cos(math.radians(38.45))
    for a in avs:
        for k in ("path", "path_group", "path_near"):
            a.pop(k, None)
        if a.get("lat") is None:
            continue
        x, y = a["lng"], a["lat"]
        best = None
        for f in feats:
            rings = f["geometry"]["coordinates"]
            if _in_ring(x, y, rings[0]) and not any(_in_ring(x, y, h) for h in rings[1:]):
                best = (0, f)
                break
            d = min(math.hypot((px - x) * kx, py - y) for px, py in rings[0]) * 111320
            if d <= 150 and (best is None or d < best[0]):
                best = (d, f)
        if best:
            a["path"] = best[1]["properties"]["name"]
            a["path_group"] = best[1]["properties"].get("group", "")
            if best[0] > 0:
                a["path_near"] = True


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
                det = uac_detail(fetch(f"{UAC}/avalanche/{r['id']}"))
                comments = det.pop("comments", "")
                a.update(det)
                # no type given, but the observer describes a loose slide: record it as loose
                if not a.get("type") and re.search(r"point.?release|\bloose\b|sluff", comments, re.I):
                    a["type"] = "Wet Loose" if re.search(r"\bwet\b", comments, re.I) else "Dry Loose"
                    a["type_from"] = "comments"
            except Exception as e:
                print(f"UAC avalanche {r['id']}: details not read ({e})")
        new.append(a)
    # keep stored avalanches that dropped off page 1 of the list (older ones in a busy season)
    ids = {a["id"] for a in new}
    new += [a for a in stored.values() if a["id"] not in ids and a["date"] >= SEASON_START]
    new.sort(key=lambda a: (a["date"], a["id"]), reverse=True)
    add_locations(new)
    add_paths(new)
    if new != data.get("avalanches"):
        added = len(ids - set(stored))
        data["avalanches"] = new
        print(f"UAC avalanches: {len(new)} this season ({added} new)")
        return True
    return False



# ---------- Utah Avalanche Center: daily danger by elevation (Moab forecast rose) ----------
# Each forecast page carries a danger rose picture (8 aspects x 3 elevation bands). The colours
# are UAC's danger scale; the band's danger here is the highest of its 8 aspects.
DANGER_RGB = {"G": (192, 192, 192), "L": (80, 184, 72), "M": (255, 242, 0), "C": (247, 148, 30),
              "H": (237, 28, 36), "X": (0, 0, 0)}
DANGER_ORDER = "GLMCHX"  # G = gray on UAC's rose (no rating: little or no snow / normal caution)
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December"]


def fetch_bytes(url, tries=3):
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=60) as r:
                return r.read()
        except Exception as e:
            last = e
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"Could not fetch {url}: {last}")


def png_rgb(data):
    """Minimal PNG reader (8-bit, non-interlaced; grey, RGB, palette or RGBA). Returns (w, h, pixel fn)."""
    import struct, zlib
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("not a PNG")
    p, idat, plte = 8, b"", None
    while p < len(data):
        n, typ = struct.unpack(">I4s", data[p:p + 8])
        body = data[p + 8:p + 8 + n]
        if typ == b"IHDR":
            w, h, depth, ctype, _, _, inter = struct.unpack(">IIBBBBB", body)
        elif typ == b"PLTE":
            plte = body
        elif typ == b"IDAT":
            idat += body
        p += 12 + n
    if depth != 8 or inter:
        raise ValueError(f"unsupported PNG (depth {depth}, interlace {inter})")
    bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[ctype]
    raw, stride = zlib.decompress(idat), w * bpp
    out, prev, i = bytearray(), bytearray(stride), 0
    for _ in range(h):
        f, line = raw[i], bytearray(raw[i + 1:i + 1 + stride])
        i += 1 + stride
        for x in range(stride):
            a = line[x - bpp] if x >= bpp else 0
            b = prev[x]
            c = prev[x - bpp] if x >= bpp else 0
            if f == 1:
                line[x] = (line[x] + a) & 255
            elif f == 2:
                line[x] = (line[x] + b) & 255
            elif f == 3:
                line[x] = (line[x] + (a + b) // 2) & 255
            elif f == 4:
                pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                line[x] = (line[x] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        out += line
        prev = line

    def px(x, y):
        k = (y * w + x) * bpp
        if ctype == 3:
            j = out[k] * 3
            return tuple(plte[j:j + 3])
        if ctype in (0, 4):
            return (out[k],) * 3
        return tuple(out[k:k + 3])
    return w, h, px


def rose_cells(png):
    """24 danger codes: above treeline N..NW, then near treeline, then below treeline."""
    w, h, px = png_rgb(png)
    if (w, h) != (400, 440):
        raise ValueError(f"danger rose is {w}x{h}, expected 400x440")
    tiers = [(200, 160, 53, 44), (200, 167.5, 89, 81.5), (200, 179, 140, 128)]  # above, near, below
    rnd = lambda v: int(math.floor(v + 0.5))

    def pt(t, a, f):
        return t[0] + f * t[2] * math.sin(a), t[1] - f * t[3] * math.cos(a)
    cells = []
    for b in range(3):
        for i in range(8):
            a = i * math.pi / 4
            if b == 0:
                x, y = pt(tiers[0], a, 0.55)
            else:
                (x0, y0), (x1, y1) = pt(tiers[b - 1], a, 1), pt(tiers[b], a, 1)
                x, y = (x0 + x1) / 2, (y0 + y1) / 2
            votes = {}
            for dx in (-2, 0, 2):
                for dy in (-2, 0, 2):
                    c = px(rnd(x + dx), rnd(y + dy))
                    votes[c] = votes.get(c, 0) + 1
            rgb = max(votes, key=votes.get)
            code, dist = min(((k, sum((p - q) ** 2 for p, q in zip(rgb, v))) for k, v in DANGER_RGB.items()),
                             key=lambda kv: kv[1])
            if dist > 40 ** 2:
                raise ValueError(f"unknown colour {rgb} on the danger rose")
            cells.append(code)
    return "".join(cells)


def band_max(cells):
    return [max(cells[b * 8:(b + 1) * 8], key=DANGER_ORDER.index) for b in range(3)]


def _uac_forecast(page):
    """(issued date, rose cells or None, previous-forecast URL) from a Moab forecast page."""
    m = re.search(r'Issued by[^<]*<br\s*/?>\s*<span class="nowrap">([^<]+)</span>', page)
    day = None
    if m:
        dm = re.search(r"(" + "|".join(MONTHS) + r") (\d{1,2}), (\d{4})", m.group(1))
        if dm:
            day = dt.date(int(dm.group(3)), MONTHS.index(dm.group(1)) + 1, int(dm.group(2)))
    im = re.search(r'compass-width[^>]*?src="([^"]+)"', page)
    src = None if not im else (im.group(1) if im.group(1).startswith("http") else UAC + im.group(1))
    pm = re.search(r'<a href="([^"]+)">&lt; Previous forecast</a>', page)
    return day, src, (pm.group(1) if pm else None)


def _danger_from(day, src):
    cells = rose_cells(fetch_bytes(src))
    above, near, below = band_max(cells)
    return dict(date=day.isoformat(), above=above, near=near, below=below, rose=cells)


def uac_danger_day(day):
    """Danger for one day from that day's Moab forecast URL, or None if there was no forecast that day."""
    page = fetch(f"{UAC}/forecast/moab/{day.month}/{day.day}/{day.year}?t={int(time.time())}", tries=1)
    d, src, _ = _uac_forecast(page)
    if d != day or not src:
        return None  # UAC shows its latest forecast when there is none for the date asked
    return _danger_from(day, src)


def update_danger(data, today):
    """Fill the last few days' danger. Starts from UAC's latest Moab forecast and follows its "Previous forecast" links,
    because a day's forecast is not always at its plain date URL (a re-issued one gets a "-1" suffix and the plain URL
    answers 403). Days still missing are then tried by date URL."""
    stored = {d["date"]: d for d in data.get("danger", [])}
    oldest = today - dt.timedelta(days=5)
    changed = False

    def add(day, src, how):
        nonlocal changed
        k = day.isoformat()
        if k < SEASON_START or k in stored or not src:
            return
        d = _danger_from(day, src)
        stored[k] = d
        changed = True
        print(f"{k}: UAC danger above/near/below treeline {d['above']}/{d['near']}/{d['below']} ({how})")

    url, seen = f"{UAC}/forecast/moab?t={int(time.time())}", 0
    try:
        while url and seen < 8:
            day, src, prev = _uac_forecast(fetch(url, tries=2))
            seen += 1
            if day is None or day < oldest:
                break
            add(day, src, "latest forecast chain")
            # a query string gets past a stale cached 403 that UAC's server sometimes keeps for the plain URL
            url = prev and prev + ("&" if "?" in prev else "?") + f"t={int(time.time())}"
    except Exception as e:
        print(f"UAC forecast chain stopped ({e})")
    for back in range(5, -1, -1):
        day = today - dt.timedelta(days=back)
        if day.isoformat() in stored or day.isoformat() < SEASON_START:
            continue
        try:
            d = uac_danger_day(day)
        except Exception as e:
            print(f"{day}: no UAC forecast at its date URL ({str(e)[-60:]})")
            continue
        if d:
            stored[day.isoformat()] = d
            changed = True
            print(f"{day}: UAC danger above/near/below treeline {d['above']}/{d['near']}/{d['below']} (date URL)")
    if changed:
        data["danger"] = sorted(stored.values(), key=lambda d: d["date"])
    return changed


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

    try:
        gb = gold_basin(days[0].isoformat(), yesterday.isoformat()) if days else {}
    except Exception as e:
        print(f"::warning::NRCS SNOTEL data not reachable ({e}); Gold Basin days will be added on the next run")
        gb = {}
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
        if row.get("goldb_tsfc_min_c") is None and (today - d).days <= 6:
            g2 = goldb_day(d)
            if g2:
                row.update(g2)
        if row.get("lsl_wind_kmh") is None and (today - d).days <= 6:
            w = lsl_wind(d)
            if w:
                row.update({c: v for c, v in w.items()})
        if row != before:
            changed.append(k)

    rows.sort(key=lambda r: r["date"])
    try:
        nsf_changed = update_nsf(data, rows, today)
    except Exception as e:
        print(f"::warning::near-surface faceting model failed ({e})")
        nsf_changed = False
    av_changed = update_avalanches(data)
    dg_changed = update_danger(data, today)
    if not changed and not av_changed and not dg_changed and not nsf_changed:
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
