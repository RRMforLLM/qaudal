"""Farm profile: what a grower provides at onboarding, joined with real field data.

    python -m backend.farm --assign     # pick real fields from OpenStreetMap + soil from SoilGrids

Sources
  data/farm_profile.json  farm-supplied attributes per well: crop, pump power, well flow, crop value.
                          No public source has these. In production they come from onboarding (and the
                          concession volume from the grower's CONAGUA REPDA title).
  OpenStreetMap           real cultivated field / orchard polygons (Overpass API) → location and hectares.
  ISRIC SoilGrids v2      field capacity (wv0033) and wilting point (wv1500) at each field → soil water.
  FAO-56 Table 12         mid-season crop coefficients Kc (published constants).

Field geometry and soil are fetched once by --assign and stored in data/farm_fields.json (fields and soil
don't change day to day). The weather, prices and aquifer data stay live.
Well markers sit at the field centroid; the actual wellhead position will come from REPDA.
"""
from __future__ import annotations

import argparse
import json
import math
import time
from pathlib import Path

import requests

DATA = Path(__file__).resolve().parent.parent / "data"
PROFILE = DATA / "farm_profile.json"
FIELDS = DATA / "farm_fields.json"

# FAO Irrigation & Drainage Paper 56. Season start and stage lengths (days: initial, development, mid, late) from
# Table 11; Kc (initial, mid, end) from Table 12. The row used for each crop is noted. Alfalfa follows FAO's rule:
# season runs from the last −4 °C in spring to the first −4 °C in fall (dates from ERA5 for the field's town).
FAO56 = {
    "Nogal":   {"start": (4, 1), "stages": (20, 10, 130, 30), "kc": (0.50, 1.10, 0.65),
                "row": "Walnuts (Utah, April) / Walnut orchard"},
    "Manzana": {"start": (3, 1), "stages": (20, 70, 120, 60), "kc": (0.45, 0.95, 0.70),
                "row": "Deciduous orchard, low latitudes (March) / Apples, no ground cover, killing frost"},
    "Algodón": {"start": (3, 1), "stages": (45, 90, 45, 45), "kc": (0.35, 1.175, 0.60),
                "row": "Cotton, Calif. desert (March) / Cotton (Kc mid 1.15–1.20, end 0.70–0.50)"},
    "Chile":   {"start": (4, 1), "stages": (25, 35, 40, 20), "kc": (0.60, 1.05, 0.90),
                "row": "Sweet peppers (bell), April / Solanum family Kc ini 0.6"},
    "Cebolla": {"start": (10, 1), "stages": (20, 35, 110, 45), "kc": (0.70, 1.05, 0.75),
                "row": "Onion (dry), arid region (October) / small vegetables Kc ini 0.7"},
    "Alfalfa": {"start": None, "stages": (10, 30, None, None), "kc": (0.40, 0.95, 0.90),
                "row": "Alfalfa, total season (last −4 °C spring → first −4 °C fall) / Alfalfa hay, averaged cuttings"},
}

# Fraction of pumped water that reaches the crop, by irrigation method. Drip and surface: FAO field application
# efficiency (Irrigation Water Management Training Manual 4: drip 90 %, surface 60 %). Sprinkler and
# micro-sprinkler: 1 − wind-drift-and-evaporation loss, Playán et al. 2005 (Agric. Water Manage. 76:139–159),
# solid-set average 15.4 % by day and 8.5 % at night. Day vs night is decided from live solar radiation.
METHOD_EFFICIENCY = {"drip": {"day": 0.90, "night": 0.90}, "surface": {"day": 0.60, "night": 0.60},
                     "sprinkler": {"day": 1 - 0.154, "night": 1 - 0.085},
                     "microsprinkler": {"day": 1 - 0.154, "night": 1 - 0.085}}


def kc_on(crop: str, day, frost: dict | None = None, season: dict | None = None) -> tuple[float, str]:
    """FAO-56 single crop coefficient for `day` (a datetime.date). Returns (Kc, stage). Kc = 0 outside the season
    (harvested, dormant or not yet planted: no irrigation requirement)."""
    from datetime import date, timedelta
    c = FAO56[crop]
    k_ini, k_mid, k_end = c["kc"]
    if season and c["start"]:
        # The canopy follows FAO-56's calendar for the crop; the farm's published season says when it irrigates.
        # Inside the farm season but before the FAO season → Kc ini (pre-budbreak); after it → Kc end (post-harvest).
        s0, s1 = date(day.year, *season["start"]), date(day.year, *season["end"])
        if not (s0 <= day <= s1):
            return 0.0, "out of season"
        f0 = date(day.year, *c["start"])
        f1 = f0 + timedelta(days=sum(c["stages"]))
        if day < f0:
            return k_ini, "pre-budbreak"
        if day >= f1:
            return k_end, "post-harvest"
        start, stages = f0, c["stages"]
    elif crop == "Alfalfa":
        ls = (frost or {}).get("last_spring")
        ff = (frost or {}).get("first_fall")
        start = date.fromisoformat(ls) + timedelta(days=1) if ls else date(day.year, 1, 1)
        end = date.fromisoformat(ff) if ff else date(day.year, 12, 31)
        ini, dev = c["stages"][:2]
        late = 10
        stages = (ini, dev, max(0, (end - start).days - ini - dev - late), late)
    else:
        start = date(day.year, *c["start"])
        stages = c["stages"]
        if day < start:  # season that started last year may still be running (e.g. fall-planted onion)
            prev = date(day.year - 1, *c["start"])
            if (day - prev).days < sum(stages):
                start = prev
    t = (day - start).days
    ini, dev, mid, late = stages
    if t < 0 or t >= ini + dev + mid + late:
        return 0.0, "out of season"
    if t < ini:
        return k_ini, "initial"
    if t < ini + dev:
        return k_ini + (k_mid - k_ini) * (t - ini) / dev, "development"
    if t < ini + dev + mid:
        return k_mid, "mid-season"
    return k_mid + (k_end - k_mid) * (t - ini - dev - mid) / late, "late season"

# Search boxes (S, W, N, E) around each site, and the OSM landuse that fits each crop
SITE_BBOX = {"delicias": (28.10, -105.60, 28.24, -105.35), "meoqui": (28.24, -105.60, 28.36, -105.40),
             "cuauhtemoc": (28.30, -107.00, 28.50, -106.75)}
CROP_LANDUSE = {"Nogal": "orchard", "Manzana": "orchard"}  # everything else: farmland
OVERPASS_MIRRORS = ["https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter"]
SOILGRIDS = "https://rest.isric.org/soilgrids/v2.0/properties/query"
UA = {"User-Agent": "acuifero-hackathon-demo (irrigation planning prototype)"}


def _area_ha(coords: list[tuple[float, float]]) -> float:
    lat0 = math.radians(sum(c[0] for c in coords) / len(coords))
    pts = [(math.radians(lon) * 6371000 * math.cos(lat0), math.radians(lat) * 6371000) for lat, lon in coords]
    a = sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1]))
    return abs(a) / 2 / 10000


def _overpass_all() -> dict[tuple, list]:
    """One Overpass request for every (site, landuse) pool; returns {(site, landuse): [fields]}."""
    parts = "".join(f'way["landuse"="{lu}"]({s},{w},{n},{e});'
                    for (s, w, n, e) in SITE_BBOX.values() for lu in ("orchard", "farmland"))
    q = f"[out:json][timeout:120];({parts});out geom;"
    last = None
    for attempt in range(4):  # public instances are busy; retry with backoff and a mirror
        url = OVERPASS_MIRRORS[attempt % len(OVERPASS_MIRRORS)]
        try:
            r = requests.post(url, data={"data": q}, headers=UA, timeout=180)
            r.raise_for_status()
            elements = r.json()["elements"]
            break
        except Exception as e:
            last = e
            time.sleep(10 * (attempt + 1))
    else:
        raise RuntimeError(f"Overpass unavailable: {last}")
    pools: dict[tuple, list] = {}
    for el in elements:
        g = [(p["lat"], p["lon"]) for p in el.get("geometry", [])]
        if len(g) < 4:
            continue
        lat, lon = sum(p[0] for p in g) / len(g), sum(p[1] for p in g) / len(g)
        site = next((k for k, (s, w, n, e) in SITE_BBOX.items() if s <= lat <= n and w <= lon <= e), None)
        if site is None:
            continue
        lu = el["tags"]["landuse"]
        pools.setdefault((site, lu), []).append({"osm_way": el["id"], "landuse": lu, "geometry": g,
                                                 "area_ha": round(_area_ha(g), 1), "lat": lat, "lon": lon})
    return pools


def _soil(lat: float, lon: float) -> dict | None:
    """Volumetric water content at field capacity (33 kPa) and wilting point (1500 kPa), 0–15 cm, m³/m³."""
    r = requests.get(SOILGRIDS, params=[("lon", lon), ("lat", lat), ("property", "wv0033"), ("property", "wv1500"),
                                         ("depth", "0-5cm"), ("depth", "5-15cm"), ("value", "mean")],
                     headers=UA, timeout=40)
    r.raise_for_status()
    vals = {}
    for layer in r.json()["properties"]["layers"]:
        d = layer["unit_measure"]["d_factor"]
        xs = [x["values"]["mean"] for x in layer["depths"] if x["values"]["mean"] is not None]
        if not xs:
            return None
        vals[layer["name"]] = sum(xs) / len(xs) / d / 100  # (10⁻² cm³/cm³) → m³/m³
    return {"fc": round(vals["wv0033"], 3), "wp": round(vals["wv1500"], 3), "source": "ISRIC SoilGrids v2 (0–15 cm)"}


def _block_geometry(b: dict) -> list[tuple[float, float]]:
    """Rectangle of ns_m × ew_m metres centred on the published coordinates."""
    dlat = b["ns_m"] / 2 / 111_320
    dlon = b["ew_m"] / 2 / (111_320 * math.cos(math.radians(b["lat"])))
    la, lo = b["lat"], b["lon"]
    return [(la - dlat, lo - dlon), (la - dlat, lo + dlon), (la + dlat, lo + dlon), (la + dlat, lo - dlon)]


def assign_fields(min_ha: float = 12, max_ha: float = 80) -> dict:
    """Locate each well's field (published block, or a real OSM field near its site) and fetch its soil."""
    profile = json.loads(PROFILE.read_text())
    used: set[int] = set()
    out = {"generated": time.strftime("%Y-%m-%d %H:%M"), "fields": {}}
    pools = None
    for w in profile["wells"]:
        if "block" in w:
            b = w["block"]
            soil = _soil(b["lat"], b["lon"])
            if soil is None:
                raise RuntimeError(f"SoilGrids has no data at the published block of {w['id']}")
            out["fields"][w["id"]] = {"osm_way": None, "landuse": "published block", "geometry": _block_geometry(b),
                                      "area_ha": round(b["ns_m"] * b["ew_m"] / 10_000, 1), "lat": b["lat"],
                                      "lon": b["lon"], "soil": soil}
            print(f"  {w['id']} {w['name']}: published block · {b['ns_m'] * b['ew_m'] / 1e4:.1f} ha · "
                  f"FC {soil['fc']} WP {soil['wp']}")
            continue
        if pools is None:
            print("  fetching real fields from OpenStreetMap …", flush=True)
            pools = {k: sorted([f for f in v if min_ha <= f["area_ha"] <= max_ha], key=lambda f: -f["area_ha"])
                     for k, v in _overpass_all().items()}
        landuse = CROP_LANDUSE.get(w["crop"], "farmland")
        for f in pools.get((w["site"], landuse), []):
            if f["osm_way"] in used:
                continue
            soil = _soil(f["lat"], f["lon"])
            time.sleep(1)
            if soil is None:  # urban/masked pixel — try the next field
                continue
            used.add(f["osm_way"])
            out["fields"][w["id"]] = {**f, "soil": soil}
            print(f"  {w['id']} {w['name']}: way {f['osm_way']} · {f['area_ha']} ha · FC {soil['fc']} WP {soil['wp']}")
            break
        else:
            raise RuntimeError(f"No suitable {landuse} field with soil data near {w['site']} for {w['id']}")
    DATA.mkdir(exist_ok=True)
    FIELDS.write_text(json.dumps(out, indent=1))
    return out


def load_farm() -> list[dict]:
    """Wells as the optimizer uses them: profile + real field (location, hectares, soil) + FAO-56 Kc."""
    profile = json.loads(PROFILE.read_text())
    fields = json.loads(FIELDS.read_text())["fields"] if FIELDS.exists() else {}
    wells = []
    for w in profile["wells"]:
        f = fields.get(w["id"])
        if f is None:
            raise RuntimeError(f"{w['id']} has no field assigned — run `python -m backend.farm --assign`")
        wells.append({**w, "area_ha": f["area_ha"], "lat": f["lat"],
                      "lon": f["lon"], "osm_way": f["osm_way"], "geometry": f["geometry"],
                      "fc": f["soil"]["fc"], "wp": f["soil"]["wp"], "field": w["well_field"]})
    return wells


def farm_meta() -> dict:
    profile = json.loads(PROFILE.read_text())
    gen = json.loads(FIELDS.read_text()).get("generated") if FIELDS.exists() else None
    return {"name": profile["farm_name"], "mode": profile.get("mode", "multi_well"), "source": profile.get("source"),
            "fields_generated": gen,
            "sources": {"fields": "published block" if profile.get("mode") == "single_block" else "OpenStreetMap (Overpass)",
                        "soil": "ISRIC SoilGrids v2", "kc": "FAO-56 Tables 11–12 (seasonal)",
                        "efficiency": "FAO TM4 / Playán et al. 2005", "farm_inputs": "farm_profile.json"}}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--assign", action="store_true", help="fetch real fields (OSM) and soil (SoilGrids)")
    if ap.parse_args().assign:
        assign_fields()
    else:
        for w in load_farm():
            print(w["id"], w["name"], w["crop"], w["area_ha"], "ha", round(w["lat"], 4), round(w["lon"], 4),
                  "FC", w["fc"], "WP", w["wp"])
