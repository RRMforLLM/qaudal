"""Data ingestion for Chihuahua, for today (live) or any past day (historical archives).

Sources (all verified 2026-11-28):
  * Open-Meteo forecast API (today) / ERA5 archive API (past days): hourly ET0, soil moisture,
    temperature and solar radiation, per town and per field; daily minima for frost dates.
  * CONAGUA SIGAGIS ArcGIS REST: aquifer water balance (DMA 2020 layer).
  * CENACE SW-PEND: hourly day-ahead (MDA) load-zone prices, MXN/MWh, for any date.
  * CFE tariff pages: Tarifa 9-N (day/night) and 9-CU energy charges for any month/year.
  * Frankfurter (ECB reference rates): USD→MXN, latest or for a date.
  * AWS Price List API: Braket SV1 price per minute (needs AWS credentials).

Every fetch has a short timeout. Today's data is cached for minutes to hours; past days are cached
permanently (they don't change). If a source is unreachable and nothing is cached, a snapshot is used and
reported with source="fallback". Each payload carries `source`: "live", "cache", "archive" or "fallback".
"""
from __future__ import annotations

import hashlib
import html as _html
import json
import re
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import certifi
import requests

TIMEOUT = 6  # seconds per HTTP call
CACHE_DIR = Path(__file__).resolve().parent.parent / "results" / "cache"
CACHE_TTL = 30 * 60  # seconds, for today's data
FOREVER = 10 ** 9

CHIHUAHUA_TZ = timezone(timedelta(hours=-6))  # America/Chihuahua (no DST since 2022)

SITES = {
    "delicias": {"name": "Delicias", "lat": 28.19, "lon": -105.47, "aquifer": "0831", "cenace_zone": "CHIHUAHUA"},
    "meoqui": {"name": "Meoqui", "lat": 28.27, "lon": -105.48, "aquifer": "0831", "cenace_zone": "CHIHUAHUA"},
    "cuauhtemoc": {"name": "Cuauhtémoc", "lat": 28.40, "lon": -106.86, "aquifer": "0805", "cenace_zone": "CUAUHTEMOC"},
    "mieleras": {"name": "Mieleras (Matamoros, Coah.)", "lat": 25.4167, "lon": -103.30, "aquifer": "0523", "cenace_zone": "LAGUNA"},
}
CENACE_ZONES = sorted({s["cenace_zone"] for s in SITES.values()})

# ---- Fallback snapshots: used only when a source is unreachable and nothing is cached.
AQUIFER_FALLBACK = {  # CONAGUA DMA 2020, hm³/yr, read 2026-11-28
    "0805": {"code": "0805", "name": "CUAUHTEMOC", "recharge_hm3": 299.4, "committed_hm3": 305.18, "availability_hm3": -7.64785},
    "0830": {"code": "0830", "name": "CHIHUAHUA-SACRAMENTO", "recharge_hm3": 56.6, "committed_hm3": 99.1095, "availability_hm3": -68.71598},
    "0831": {"code": "0831", "name": "MEOQUI-DELICIAS", "recharge_hm3": 211.2, "committed_hm3": 371.612, "availability_hm3": -165.03836},
    # Not yet read from the DMA 2020 layer (CONAGUA blocked automated requests); values from CONAGUA DR_0523 (2002).
    "0523": {"code": "0523", "name": "PRINCIPAL-REGION LAGUNERA", "recharge_hm3": 518.9, "committed_hm3": 642.491952, "availability_hm3": -123.591952,
             "note": "CONAGUA DR_0523 (2002)"},
}
CENACE_FALLBACK = [667.03, 463.72, 445.70, 436.13, 439.85, 440.63, 445.68, 443.90, 401.03, 386.68,  # 2026-11-28
                   362.44, 284.64, 285.31, 281.99, 285.66, 294.69, 417.05, 608.06, 1233.13, 1193.11,
                   557.55, 699.69, 641.64, 438.66]
CFE_FALLBACK = {"9N_day": 0.760, "9N_night": 0.380, "9CU": 0.760, "year": 2026, "month": 11}
FX_FALLBACK = 19.5117          # 2026-11-27
SV1_FALLBACK_USD_MIN = 0.075   # AWS Price List, us-east-1
CFE_NIGHT_HOURS = range(0, 8)  # Tarifa 9-N: periodo nocturno 00:00:01–08:00:00 (CFE)

HOURLY = "et0_fao_evapotranspiration,temperature_2m,shortwave_radiation"
SM_FORECAST = "soil_moisture_3_to_9cm"   # Open-Meteo forecast layer
SM_ARCHIVE = "soil_moisture_0_to_7cm"    # ERA5 archive layer


# --------------------------------------------------------------------------- helpers

def _cache_get(key: str, ttl: float = CACHE_TTL):
    p = CACHE_DIR / f"{key}.json"
    if p.exists() and time.time() - p.stat().st_mtime < ttl:
        return json.loads(p.read_text())
    return None


def _cache_put(key: str, value) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    (CACHE_DIR / f"{key}.json").write_text(json.dumps(value))


def _cache_any(key: str):
    p = CACHE_DIR / f"{key}.json"
    return json.loads(p.read_text()) if p.exists() else None


def _relay_info(data) -> dict | None:
    """Caches shipped by deploy/redeploy.sh carry a "_relay" block: they were fetched from another network
    (the server's own requests are blocked), so they must not be reported as fetched by the server."""
    return data.get("_relay") if isinstance(data, dict) else None


def _strip_relay(data):
    return {k: v for k, v in data.items() if k != "_relay"} if isinstance(data, dict) else data


def _fetched_at(key: str) -> str | None:
    p = CACHE_DIR / f"{key}.json"
    return datetime.fromtimestamp(p.stat().st_mtime, CHIHUAHUA_TZ).isoformat(timespec="minutes") if p.exists() else None


def today() -> date:
    return datetime.now(CHIHUAHUA_TZ).date()


def _is_past(day: date) -> bool:
    return day < today()


def _parse_hourly(h: dict, sm_key: str) -> dict:
    def series(k, fill):
        return [v if v is not None else fill for v in h.get(k, [])[:24]] or [fill] * 24
    return {"et0": series("et0_fao_evapotranspiration", 0.0),
            "soil_moisture": series(sm_key, None),
            "temperature": series("temperature_2m", None),
            "radiation": series("shortwave_radiation", 0.0)}


# --------------------------------------------------------------------------- weather

def fetch_weather_points(points: dict[str, tuple[float, float]], day: date | None = None) -> dict:
    """Hourly weather for many coordinates in one call. points = {id: (lat, lon)}.
    Today → Open-Meteo forecast; past days → ERA5 archive."""
    day = day or today()
    ids = list(points)
    past = _is_past(day)
    digest = hashlib.sha1(json.dumps(sorted(points.items())).encode()).hexdigest()[:10]
    key = f"wx_{digest}_{day:%Y%m%d}"
    cached = _cache_get(key, ttl=FOREVER if past else CACHE_TTL)
    if cached:
        t = _fetched_at(key)
        return {k: {**v, "source": "archive" if past else "cache", "fetched_at": t} for k, v in cached.items()}
    sm = SM_ARCHIVE if past else SM_FORECAST
    params = {"latitude": ",".join(f"{points[i][0]:.4f}" for i in ids),
              "longitude": ",".join(f"{points[i][1]:.4f}" for i in ids),
              "hourly": f"{HOURLY},{sm}", "timezone": "America/Chihuahua",
              "start_date": f"{day:%Y-%m-%d}", "end_date": f"{day:%Y-%m-%d}"}
    url = "https://archive-api.open-meteo.com/v1/archive" if past else "https://api.open-meteo.com/v1/forecast"
    try:
        r = requests.get(url, params=params, timeout=TIMEOUT + 6)
        r.raise_for_status()
        body = r.json()
        body = body if isinstance(body, list) else [body]
        out = {i: {**_parse_hourly(b["hourly"], sm), "soil_layer": sm} for i, b in zip(ids, body)}
        _cache_put(key, out)
        t = _fetched_at(key)
        return {k: {**v, "source": "archive" if past else "live", "fetched_at": t} for k, v in out.items()}
    except Exception:
        stale = _cache_any(key)
        if stale:
            return {k: {**v, "source": "cache"} for k, v in stale.items()}
        return {}


def fetch_weather(site_key: str, day: date | None = None) -> dict:
    s = SITES[site_key]
    res = fetch_weather_points({site_key: (s["lat"], s["lon"])}, day)
    return res.get(site_key) or {"et0": [0.0] * 24, "soil_moisture": [None] * 24, "temperature": [None] * 24,
                                 "radiation": [0.0] * 24, "source": "fallback"}


def fetch_frost_dates(lat: float, lon: float, year: int) -> dict:
    """Last spring and first fall day with Tmin ≤ −4 °C (FAO-56 alfalfa season bounds), from ERA5."""
    key = f"frost_{lat:.3f}_{lon:.3f}_{year}"
    cached = _cache_get(key, ttl=FOREVER if year < today().year else 24 * 3600)  # current year is still filling in
    if cached:
        return cached
    try:
        r = requests.get("https://archive-api.open-meteo.com/v1/archive", timeout=TIMEOUT + 10, params={
            "latitude": lat, "longitude": lon, "start_date": f"{year}-01-01",
            "end_date": f"{min(date(year, 12, 31), today() - timedelta(days=6)):%Y-%m-%d}",
            "daily": "temperature_2m_min", "timezone": "America/Chihuahua"})
        r.raise_for_status()
        d = r.json()["daily"]
        frost = [t for t, v in zip(d["time"], d["temperature_2m_min"]) if v is not None and v <= -4]
        spring = [t for t in frost if t < f"{year}-07-01"]
        fall = [t for t in frost if t >= f"{year}-07-01"]
        out = {"year": year, "last_spring": spring[-1] if spring else None, "first_fall": fall[0] if fall else None,
               "source": "ERA5 (Open-Meteo archive)"}
        _cache_put(key, out)
        return out
    except Exception:
        return {"year": year, "last_spring": None, "first_fall": None, "source": "unavailable"}


# --------------------------------------------------------------------------- aquifers

def fetch_aquifers(codes=("0523", "0805", "0830", "0831")) -> dict:
    """Recharge, committed volume and availability (negative = deficit), hm³/yr, from CONAGUA DMA 2020."""
    codes = tuple(c for c in codes if re.fullmatch(r"\d{4}", str(c)))
    key = "aquifers"
    cached = _cache_get(key, ttl=24 * 3600)
    if cached and not _relay_info(cached):
        return {"aquifers": {**{k: v for k, v in AQUIFER_FALLBACK.items() if k not in cached}, **cached}, "source": "cache"}
    in_list = ",".join(f"'{c}'" for c in codes)
    try:
        r = requests.get(
            "https://sigagis.conagua.gob.mx/ArcGIS/rest/services/Acuiferos_DMA_17092020/MapServer/0/query",
            params={"where": f"CLV_ACUI IN ({in_list})",
                    "outFields": "CLV_ACUI,NOM_ACUI,RECARGA_TO,VCAS,DMA_POSITI,DMA_NEGATI",
                    "returnGeometry": "false", "f": "json"}, timeout=TIMEOUT)
        r.raise_for_status()
        out = {}
        for f in r.json()["features"]:
            a = f["attributes"]
            avail = a["DMA_NEGATI"] if a["DMA_NEGATI"] else a["DMA_POSITI"]
            out[a["CLV_ACUI"]] = {"code": a["CLV_ACUI"], "name": a["NOM_ACUI"], "recharge_hm3": a["RECARGA_TO"],
                                  "committed_hm3": a["VCAS"], "availability_hm3": avail}
        if not out:
            raise ValueError("empty response")
        out = {**{k: v for k, v in AQUIFER_FALLBACK.items() if k not in out}, **out}
        _cache_put(key, out)
        return {"aquifers": out, "source": "live"}
    except Exception:
        stale = _cache_any(key)
        if stale:
            relay = _relay_info(stale)
            stale = _strip_relay(stale)
            stale = {**{k: v for k, v in AQUIFER_FALLBACK.items() if k not in stale}, **stale}
            if relay:
                return {"aquifers": stale, "source": "relay", "fetched_at": relay.get("fetched_at")}
            return {"aquifers": stale, "source": "stale", "fetched_at": _fetched_at(key)}
        return {"aquifers": AQUIFER_FALLBACK, "source": "fallback"}


# --------------------------------------------------------------------------- energy prices

def fetch_cenace_prices(zone: str = "CHIHUAHUA", day: date | None = None) -> dict:
    """Hourly MDA load-zone price (MXN/MWh, 24 values) for a date."""
    day = day or today()
    past = _is_past(day)
    key = f"cenace_{zone}_{day:%Y%m%d}"
    cached = _cache_get(key, ttl=FOREVER if past else 6 * 3600)
    if cached:
        return {"prices": cached, "zone": zone, "date": f"{day:%Y-%m-%d}", "source": "archive" if past else "cache",
                "fetched_at": _fetched_at(key)}
    d = f"{day:%Y/%m/%d}"
    try:
        r = requests.get(f"https://ws01.cenace.gob.mx:8082/SWPEND/SIM/SIN/MDA/{zone}/{d}/{d}/JSON", timeout=TIMEOUT)
        r.raise_for_status()
        vals = [v for v in r.json()["Resultados"][0].get("Valores", []) if v.get("fecha", f"{day:%Y-%m-%d}") == f"{day:%Y-%m-%d}"]
        if len(vals) < 24:
            raise ValueError("no prices published")
        vals.sort(key=lambda v: int(v["hora"]))
        prices = [float(v["pz"]) for v in vals[:24]]
        _cache_put(key, prices)
        return {"prices": prices, "zone": zone, "date": f"{day:%Y-%m-%d}", "source": "archive" if past else "live",
                "fetched_at": _fetched_at(key)}
    except Exception:
        return {"prices": CENACE_FALLBACK, "zone": zone, "date": "2026-11-28", "source": "fallback"}


def fetch_cfe_tariffs(day: date | None = None) -> dict:
    """Energy charges (MXN/kWh) for CFE Tarifa 9-N (day/night) and 9-CU for the month of `day`, read from CFE."""
    day = day or today()
    key = f"cfe_{day:%Y%m}"
    current = (day.year, day.month) == (today().year, today().month)
    cached = _cache_get(key, ttl=24 * 3600 if current else FOREVER)
    if cached and not _relay_info(cached):
        return {**cached, "source": "cache" if current else "archive", "fetched_at": _fetched_at(key)}
    base = "https://app.cfe.mx/Aplicaciones/CCFE/Tarifas/TarifasCRENegocio/Tarifas/{}.aspx"

    def read(page: str) -> list[float]:
        s = requests.Session()
        s.verify = _cfe_ca_bundle()
        r = s.get(base.format(page), timeout=TIMEOUT + 6)
        r.raise_for_status()
        form = dict(re.findall(r'<input type="hidden" name="([^"]+)" id="[^"]*" value="([^"]*)"', r.text))
        dd = "ctl00$ContentPlaceHolder1$MesVerano1$ddMesConsulta"
        form.update({"__EVENTTARGET": dd, "__EVENTARGUMENT": "", dd: str(day.month)})
        for k in re.findall(r'<select name="([^"]+ddAnio)"', r.text):
            form[k] = str(day.year)
        r2 = s.post(base.format(page), data=form, timeout=TIMEOUT + 6)
        r2.raise_for_status()
        text = _html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r2.text)))
        seg = text[text.find("CONSUMIDA" if "CONSUMIDA" in text else "consumida"):]
        seg = seg[:seg.find("Energía excedente")]
        return [float(x) for x in re.findall(r"\$\s?([0-9]+\.[0-9]{3})", seg)]

    try:
        n = read("AgricolaNocturna")   # [day, night]
        cu = read("AgricolaCargoUnico")
        if len(n) < 2 or not cu:
            raise ValueError("tariff table not found")
        out = {"9N_day": n[0], "9N_night": n[1], "9CU": cu[0], "year": day.year, "month": day.month,
               "night_hours": "00:00–08:00", "url": base.format("AgricolaNocturna")}
        _cache_put(key, out)
        return {**out, "source": "live" if current else "archive"}
    except Exception:
        stale = _cache_any(key)
        if stale:
            relay = _relay_info(stale)
            if relay:
                return {**_strip_relay(stale), "source": "relay", "fetched_at": relay.get("fetched_at")}
            return {**stale, "source": "stale", "fetched_at": _fetched_at(key)}
        return {**CFE_FALLBACK, "night_hours": "00:00–08:00", "source": "fallback"}


def _cfe_ca_bundle() -> str:
    """app.cfe.mx omits its intermediate certificate. Verify against certifi's roots plus that intermediate
    (Entrust EV TLS Issuing RSA CA 2, from the AIA URL in CFE's certificate), shipped in backend/certs/."""
    out = CACHE_DIR / "cfe_ca_bundle.pem"
    if not out.exists():
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        inter = Path(__file__).resolve().parent / "certs" / "entrust_ev_tls_issuing_rsa_ca2.pem"
        out.write_text(Path(certifi.where()).read_text() + "\n" + inter.read_text())
    return str(out)


def cfe_9n_prices(t: dict) -> list[float]:
    """Hourly MXN/MWh under Tarifa 9-N (hour index 0 = 00:00–01:00)."""
    return [(t["9N_night"] if h in CFE_NIGHT_HOURS else t["9N_day"]) * 1000 for h in range(24)]


def fetch_fx(day: date | None = None) -> dict:
    """USD→MXN reference rate (ECB, via Frankfurter): latest, or for a past date."""
    past = day is not None and _is_past(day)
    key = f"fx_{(day or today()):%Y%m%d}"
    cached = _cache_get(key, ttl=FOREVER if past else 12 * 3600)
    if cached:
        return {**cached, "source": "archive" if past else "cache", "fetched_at": _fetched_at(key)}
    try:
        path = f"{day:%Y-%m-%d}" if past else "latest"
        r = requests.get(f"https://api.frankfurter.dev/v1/{path}", params={"base": "USD", "symbols": "MXN"}, timeout=TIMEOUT)
        r.raise_for_status()
        d = r.json()
        out = {"usd_mxn": d["rates"]["MXN"], "date": d["date"]}
        _cache_put(key, out)
        return {**out, "source": "archive" if past else "live", "fetched_at": _fetched_at(key)}
    except Exception:
        stale = _cache_any(key)
        return {**stale, "source": "stale", "fetched_at": _fetched_at(key)} if stale else {"usd_mxn": FX_FALLBACK, "date": "2026-11-27", "source": "fallback"}


def fetch_sv1_price() -> dict:
    """Braket SV1 on-demand price (USD per minute) from the AWS Price List API."""
    key = "sv1_price"
    cached = _cache_get(key, ttl=7 * 24 * 3600)
    if cached:
        return {**cached, "source": "cache"}
    try:
        import boto3
        c = boto3.client("pricing", region_name="us-east-1")
        resp = c.get_products(ServiceCode="AmazonBraket", MaxResults=100, Filters=[
            {"Type": "TERM_MATCH", "Field": "location", "Value": "US East (N. Virginia)"}])
        for item in resp["PriceList"]:
            p = json.loads(item)
            if "ExecutionDuration-SV1" in p["product"]["attributes"].get("usagetype", ""):
                dim = next(iter(next(iter(p["terms"]["OnDemand"].values()))["priceDimensions"].values()))
                out = {"usd_per_min": float(dim["pricePerUnit"]["USD"])}
                _cache_put(key, out)
                return {**out, "source": "live"}
        raise ValueError("SV1 price not found")
    except Exception:
        stale = _cache_any(key)
        return {**stale, "source": "cache"} if stale else {"usd_per_min": SV1_FALLBACK_USD_MIN, "source": "fallback"}


# --------------------------------------------------------------------------- bundle

MAX_FUTURE_DAYS = 6   # plans for upcoming days use the Open-Meteo forecast


def get_live_data(day: date | None = None, farm_id: str | None = None) -> dict:
    """Everything the optimizer needs for `day` (default today) and one farm (default: Tierra Blanca).
    Past days use archived data; today and the next few days use live data and the weather forecast."""
    from .farm import farm_meta, load_farm, load_profile  # local import: farm.py does not import this module
    day = day or today()
    wells = load_farm(farm_id)
    profile = load_profile(farm_id)
    # Each well's "site" is either a known town (SITES) or the farm itself (farms added through the API)
    sites = {}
    for w in wells:
        base = SITES.get(w["site"], {})
        sites[w["site"]] = {"name": base.get("name") or profile.get("location_label") or w["site"],
                            "lat": base.get("lat", w["lat"]), "lon": base.get("lon", w["lon"]),
                            "aquifer": w.get("aquifer") or base.get("aquifer"),
                            "cenace_zone": w.get("cenace_zone") or base.get("cenace_zone")}
    town_wx = fetch_weather_points({k: (s["lat"], s["lon"]) for k, s in sites.items()}, day)
    tariffs = fetch_cfe_tariffs(day)
    well_weather = fetch_weather_points({w["id"]: (w["lat"], w["lon"]) for w in wells}, day)
    farm = {**farm_meta(farm_id), "wells": [{k: w.get(k) for k in ("id", "well", "name", "crop", "site", "area_ha", "lat",
                                                                     "lon", "fc", "wp", "osm_way", "irrigation_method")}
                                            for w in wells]}
    frost = {k: fetch_frost_dates(s["lat"], s["lon"], day.year) for k, s in sites.items()}
    zones = sorted({s["cenace_zone"] for s in sites.values() if s["cenace_zone"]})
    codes = tuple(sorted({s["aquifer"] for s in sites.values() if s["aquifer"]} | set(AQUIFER_FALLBACK)))
    empty = {"et0": [0.0] * 24, "soil_moisture": [None] * 24, "temperature": [None] * 24, "radiation": [0.0] * 24,
             "source": "fallback"}
    return {
        "date": day.isoformat(),
        "is_today": day == today(),
        "is_future": day > today(),
        "farm_id": farm_id,
        "timestamp": datetime.now(CHIHUAHUA_TZ).isoformat(timespec="minutes"),
        "sites": {k: {**s, "weather": town_wx.get(k, empty)} for k, s in sites.items()},
        "well_weather": well_weather,
        "frost": frost,
        "farm": farm,
        "aquifers": fetch_aquifers(codes),
        "cenace": {z: fetch_cenace_prices(z, day) for z in zones},
        "cfe": tariffs,
        "cfe_9n": {"prices": cfe_9n_prices(tariffs), "day_mxn_kwh": tariffs["9N_day"],
                   "night_mxn_kwh": tariffs["9N_night"], "night_hours": "00:00–08:00", "source": tariffs["source"]},
        "fx": fetch_fx(day if _is_past(day) else None),
        "sv1_price": fetch_sv1_price(),
    }


if __name__ == "__main__":
    import sys
    d = get_live_data(date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else None)
    print("date", d["date"])
    for k, s in d["sites"].items():
        w = s["weather"]
        sm = [x for x in w["soil_moisture"] if x is not None]
        print(f"{s['name']:<11} ET0 {sum(w['et0']):.2f} mm  SM {sum(sm)/max(len(sm),1):.3f}  [{w['source']}]")
    print(f"CFE 9-N day {d['cfe']['9N_day']} night {d['cfe']['9N_night']} · 9-CU {d['cfe']['9CU']} [{d['cfe']['source']}]")
    print(f"USD→MXN {d['fx']['usd_mxn']} [{d['fx']['source']}] · SV1 ${d['sv1_price']['usd_per_min']}/min [{d['sv1_price']['source']}]")
    print(f"Field weather: {len(d['well_weather'])} fields [{next(iter(d['well_weather'].values()), {}).get('source')}]")
    print("Frost:", {k: (v['last_spring'], v['first_fall']) for k, v in d["frost"].items()})
    for z, p in d["cenace"].items():
        print(f"CENACE {z:<11} min {min(p['prices']):.0f} max {max(p['prices']):.0f} MXN/MWh [{p['source']}]")
