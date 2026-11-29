"""Satellite crop monitoring: the field's real canopy from Sentinel-2, turned into a crop coefficient.

Data: Sentinel-2 Level-2A surface reflectance (ESA Copernicus), served by Microsoft Planetary Computer:
  STAC search  https://planetarycomputer.microsoft.com/api/stac/v1/search
  statistics   https://planetarycomputer.microsoft.com/api/data/v1/item/statistics  (mean NDVI over the field polygon)
No account or key is needed. For each plan date the newest scene within LOOKBACK_DAYS before it, with scene
cloud cover below MAX_CLOUD %, is used. Processing baseline ≥ 04.00 adds +1000 to the bands; it is removed.

Method (all published):
  NDVI = (NIR − Red) / (NIR + Red)                    Sentinel-2 bands B08 and B04
  fc   = (NDVI − NDVI_soil) / (NDVI_full − NDVI_soil)  linear scaling, Gutman & Ignatov (1998) Int. J. Remote Sens.
         NDVI_soil = 0.15, NDVI_full = 0.85            (typical bare-soil and full-canopy values)
  Kd   = min(1, ML·fc, fc^(1/(1+h)))                   density coefficient, Allen & Pereira (2009) Irrig. Sci. 28:17–34
         ML = 2.0, h = crop height (m), FAO-56 Table 12
  Kc   = Kc_min + Kd · (Kc_mid − Kc_min)               Kc_min = 0.15 (bare soil), Kc_mid from FAO-56 Table 12

If the field shows almost no canopy (fc < MIN_FC) while the crop should be growing, the satellite can't see the
crop at the registered point (wrong location, or no crop planted). The plan then keeps FAO-56 values and says so.
"""
from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta

import requests

from .data_pipeline import FOREVER, _cache_get, _cache_put

STAC = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
STATS = "https://planetarycomputer.microsoft.com/api/data/v1/item/statistics"
LOOKBACK_DAYS = 20
MAX_CLOUD = 20
NDVI_SOIL, NDVI_FULL = 0.15, 0.85
ML = 2.0
KC_MIN = 0.15
MIN_FC = 0.10
CROP_HEIGHT_M = {"Nogal": 4.5, "Manzana": 4.0, "Alfalfa": 0.7, "Chile": 0.7, "Algodón": 1.35, "Cebolla": 0.4}  # FAO-56 Table 12


def _geojson(geometry_latlon: list) -> dict:
    ring = [[lo, la] for la, lo in geometry_latlon]
    return {"type": "Polygon", "coordinates": [ring + [ring[0]]]}


def field_ndvi(geometry_latlon: list, day: date) -> dict | None:
    """Mean NDVI over the field from the newest clear Sentinel-2 scene on or before `day` (or the latest one
    for future days). Returns None when no clear scene is available."""
    geom = _geojson(geometry_latlon)
    gkey = hashlib.sha1(json.dumps(geom).encode()).hexdigest()[:10]
    end = min(day, date.today())
    key = f"s2_{gkey}_{end:%Y%m%d}"
    cached = _cache_get(key, ttl=FOREVER if end < date.today() else 6 * 3600)
    if cached:
        return cached or None
    try:
        s = requests.post(STAC, timeout=40, json={
            "collections": ["sentinel-2-l2a"], "intersects": geom,
            "datetime": f"{end - timedelta(days=LOOKBACK_DAYS):%Y-%m-%d}/{end:%Y-%m-%d}",
            "query": {"eo:cloud_cover": {"lt": MAX_CLOUD}},
            "sortby": [{"field": "datetime", "direction": "desc"}], "limit": 1})
        s.raise_for_status()
        feats = s.json().get("features", [])
        if not feats:
            _cache_put(key, {})
            return None
        it = feats[0]
        off = 1000 if float(it["properties"].get("s2:processing_baseline", "0") or 0) >= 4.0 else 0
        expr = f"((B08-{off})-(B04-{off}))/((B08-{off})+(B04-{off}))"
        r = requests.post(STATS, timeout=60, params={"collection": "sentinel-2-l2a", "item": it["id"],
                                                    "expression": expr, "asset_as_band": "True"},
                          json={"type": "Feature", "geometry": geom, "properties": {}})
        r.raise_for_status()
        st = next(iter(r.json()["properties"]["statistics"].values()))
        out = {"scene": it["id"], "date": it["properties"]["datetime"][:10],
               "cloud_pct": round(float(it["properties"]["eo:cloud_cover"]), 1),
               "ndvi": round(float(st["mean"]), 3), "ndvi_std": round(float(st["std"]), 3), "pixels": int(st["count"]),
               "source": "Sentinel-2 L2A · Microsoft Planetary Computer"}
        _cache_put(key, out)
        return out
    except Exception:
        return None


def kc_from_ndvi(ndvi: float, crop: str, kc_mid: float) -> dict:
    fc = max(0.0, min(1.0, (ndvi - NDVI_SOIL) / (NDVI_FULL - NDVI_SOIL)))
    h = CROP_HEIGHT_M.get(crop, 1.0)
    kd = min(1.0, ML * fc, fc ** (1 / (1 + h))) if fc > 0 else 0.0
    return {"fc": round(fc, 3), "kd": round(kd, 3), "kc": round(KC_MIN + kd * (kc_mid - KC_MIN), 3), "height_m": h}


def satellite_kc(well: dict, day: date, kc_mid: float) -> dict | None:
    """Everything the plan needs: NDVI scene info plus fc, Kd and Kc, and whether the crop is visible."""
    n = field_ndvi(well["geometry"], day)
    if not n:
        return None
    k = kc_from_ndvi(n["ndvi"], well["crop"], kc_mid)
    return {**n, **k, "crop_visible": k["fc"] >= MIN_FC}
