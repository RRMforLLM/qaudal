"""Hourly pump plan for a single irrigation block (data/farm_profile.json with mode "single_block").

With one block and one well, the day's problem is: deliver the crop's water need (or the CONAGUA quota, if
smaller) using the fewest-cost pumping hours. The exact optimum is to pump in the cheapest hours, so no
heuristic or quantum solver is needed here. The QUBO engines are benchmarked on multi-well instances
(see qubo_solver / benchmarks).

Water need = FAO-56 crop evapotranspiration for the plan date (ETc = Kc·ET0, Kc on the farm's published
season) over the block area, gross of the irrigation method's losses. The comparison "fixed timer" pumps
the same need starting at 08:00, the start of the 9-N day period.
"""
from __future__ import annotations

import math
from datetime import date

from .farm import METHOD_EFFICIENCY, kc_on, load_farm

DAYS_PER_MONTH = 30
# Comparison schedule when the grower hasn't told us when they pump today: start of the CFE 9-N day period.
# This is a labeled convention (context.baseline_source = "convention"), replaced by the farm's own hour.
CONVENTION_START_H = 8
TARIFFS = {"9N": "cfe9n", "9CU": "cfe9cu"}


def _hourly_price_mxn_kwh(live: dict, site: str, pricing: str) -> list[float]:
    if pricing == "cfe9n":
        return [p / 1000 for p in live["cfe_9n"]["prices"]]
    if pricing == "cfe9cu":            # single charge: same price every hour (CFE, read live)
        return [live["cfe"]["9CU"]] * 24
    zone = live["sites"][site]["cenace_zone"]
    return [p / 1000 for p in live["cenace"][zone]["prices"]]


def _fill(hours_order: list[int], need_h: float) -> list[float]:
    """Fraction of each hour (0..1) the pump runs, filling `need_h` hours in the given order."""
    on = [0.0] * 24
    left = need_h
    for h in hours_order:
        if left <= 1e-9:
            break
        on[h] = min(1.0, left)
        left -= on[h]
    return on


def _metrics(on: list[float], price: list[float], kw: float, flow: float, cheap: list[int]) -> dict:
    kwh = sum(on) * kw
    cost = sum(f * p * kw for f, p in zip(on, price))
    return {"hourly": [round(x, 4) for x in on], "pump_hours": round(sum(on), 3), "energy_kwh": kwh,
            "pump_cost_mxn": cost, "water_m3": sum(on) * flow, "mxn_per_kwh": cost / kwh if kwh else 0.0,
            "night_share": (sum(on[h] for h in cheap) / sum(on)) if sum(on) else 0.0}


def plan_block(live: dict, cap_pct: float = 100.0, et0_mult: float = 1.0, pricing: str | None = None,
               baseline_start_h: int | None = None) -> dict:
    """pricing: None = the farm's registered CFE tariff; "cfe9n" / "cfe9cu" / "cenace" = what-if.
    baseline_start_h: hour the comparison timer starts; None = the farm's registered hour (or the convention)."""
    import json
    from .farm import PROFILE
    from .farm import load_profile
    farm_id = live.get("farm_id")
    profile = load_profile(farm_id)
    w = load_farm(farm_id)[0]
    day = date.fromisoformat(live["date"])
    wx = live.get("well_weather", {}).get(w["id"]) or live["sites"][w["site"]]["weather"]
    season = (w.get("practice") or {}).get("season")
    kc_fao, stage = kc_on(w["crop"], day, live.get("frost", {}).get(w["site"]), season)
    kc, kc_source, sat, sat_note = kc_fao, "fao56", None, None
    try:   # satellite canopy (Sentinel-2): measured crop coefficient for this field
        from .farm import FAO56
        from .satellite import satellite_kc
        sat = satellite_kc(w, day, FAO56[w["crop"]]["kc"][1])
    except Exception:
        sat = None
    in_farm_season = True
    if season:
        s0, s1 = date(day.year, *season["start"]), date(day.year, *season["end"])
        in_farm_season = s0 <= day <= s1
    if sat and in_farm_season:
        if sat["crop_visible"]:
            kc, kc_source = sat["kc"], "satellite"
            if kc_fao == 0:
                stage = "active canopy"          # FAO's calendar says dormant, but the field is green
        elif kc_fao > 0:
            sat_note = "no_crop_visible"         # registered point shows no canopy: keep FAO-56, warn the user
    eff = METHOD_EFFICIENCY[w["irrigation_method"]]["night"]  # drip: same day and night
    et0 = sum(wx["et0"])
    etc_mm = et0 * et0_mult * kc
    need_m3 = etc_mm * w["area_ha"] * 10 / eff                  # 1 mm·ha = 10 m³, gross of losses
    quota_m3 = cap_pct / 100 * need_m3
    flow, kw = w["flow_m3h"], w["pump_kw"]
    max_m3 = 24 * flow
    deliver_m3 = min(need_m3, quota_m3, max_m3)
    farm_tariff = TARIFFS.get(str(w.get("cfe_tariff") or "").upper())
    if pricing is None:
        pricing, tariff_source = (farm_tariff, "farm") if farm_tariff else ("cfe9n", "assumed")
    else:
        tariff_source = "farm" if pricing == farm_tariff else "scenario"
    if pricing == "cenace" and not live["sites"][w["site"]].get("cenace_zone"):
        pricing, tariff_source = (farm_tariff or "cfe9n"), ("farm" if farm_tariff else "assumed")
    price = _hourly_price_mxn_kwh(live, w["site"], pricing)
    lo, hi = min(price), max(price)
    flat = hi - lo < 1e-9
    if pricing == "cenace":
        cheap_hours = sorted(sorted(range(24), key=lambda h: (price[h], h))[:8])
    else:
        cheap_hours = [] if flat else [h for h in range(24) if price[h] <= lo + 1e-9]

    if baseline_start_h is not None:
        start_h, baseline_source = int(baseline_start_h) % 24, "scenario"
    elif w.get("current_start_h") is not None:
        start_h, baseline_source = int(w["current_start_h"]) % 24, "farm"
    else:
        start_h, baseline_source = CONVENTION_START_H, "convention"

    opt_order = sorted(range(24), key=lambda h: (price[h], h))           # cheapest hours first (exact optimum)
    fixed_order = [(start_h + i) % 24 for i in range(24)]                # the farm's current timer
    opt = _metrics(_fill(opt_order, deliver_m3 / flow), price, kw, flow, cheap_hours)
    fixed = _metrics(_fill(fixed_order, min(need_m3, max_m3) / flow), price, kw, flow, cheap_hours)  # ignores the quota
    fixed_same = _metrics(_fill(fixed_order, deliver_m3 / flow), price, kw, flow, cheap_hours)       # same water

    published = (w.get("practice") or {}).get("mean_depth_mm_day")
    site = live["sites"][w["site"]]
    aq_code = w.get("aquifer") or site["aquifer"]
    aq = live["aquifers"]["aquifers"].get(aq_code, {})
    saved = fixed_same["pump_cost_mxn"] - opt["pump_cost_mxn"]
    return {
        "date": live["date"], "is_today": live.get("is_today"), "is_future": live.get("is_future", False),
        "farm_id": farm_id or "tierra-blanca",
        "scenario": {"cap_pct": cap_pct, "et0_mult": et0_mult, "pricing": pricing,
                     "fixed_timer_start_h": start_h},
        "context": {"farm_name": profile.get("farm_name"), "location_label": profile.get("location_label"),
                    "user_created": profile.get("user_created", False),
                    "flow_source": w.get("flow_source", "derived"), "pump_source": w.get("pump_source", "derived"),
                    "source_short": profile.get("source_short"), "crop": w["crop"], "site_name": site["name"],
                    "cenace_zone": site["cenace_zone"], "aquifer_code": aq_code, "aquifer_name": aq.get("name"),
                    "aquifer_note": aq.get("note"), "cheap_hours": cheap_hours,
                    "price_low_mxn_kwh": lo, "price_high_mxn_kwh": hi, "flat_tariff": flat,
                    "tariff": pricing, "tariff_source": tariff_source, "baseline_source": baseline_source},
        "farm": {k: w.get(k) for k in ("id", "well", "name", "crop", "area_ha", "lat", "lon", "geometry", "fc", "wp",
                                       "irrigation_method", "flow_m3h", "pump_kw", "flow_provenance",
                                       "pump_provenance", "flow_provenance_es", "pump_provenance_es", "block", "orchard", "practice", "site", "aquifer")},
        "agronomy": {"et0_mm": et0, "kc": kc, "kc_fao": kc_fao, "kc_source": kc_source, "satellite": sat,
                     "satellite_note": sat_note, "stage": stage, "etc_mm": etc_mm, "efficiency": eff,
                     "need_m3": need_m3, "published_practice_mm_day": published,
                     "published_practice_m3": published * w["area_ha"] * 10 if published else None,
                     "in_season": kc > 0},
        "quota_m3": quota_m3, "deliver_m3": deliver_m3,
        "need_met_pct": 100 * deliver_m3 / need_m3 if need_m3 else 100.0,
        "well_limited": min(need_m3, quota_m3) > max_m3,
        "quota_limited": quota_m3 < need_m3 and quota_m3 <= max_m3,
        "well_capacity_m3": max_m3,
        "price_mxn_kwh": price,
        "optimized": opt, "fixed_timer": fixed, "fixed_timer_same_water": fixed_same,
        "savings": {"mxn_day": saved, "mxn_month": saved * DAYS_PER_MONTH,
                    "pct": 100 * saved / fixed_same["pump_cost_mxn"] if fixed_same["pump_cost_mxn"] else 0.0,
                    "basis": "same water delivered; only the pumping hours differ"},
        "quota_check": {"fixed_timer_m3": fixed["water_m3"], "fixed_timer_over_m3": max(0.0, fixed["water_m3"] - quota_m3)},
        "solver": {"engine": "exact (cheapest hours)",
                   "reason": "One block and one well: pumping in the cheapest hours is provably optimal."},
    }
