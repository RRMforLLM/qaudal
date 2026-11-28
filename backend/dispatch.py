"""Field dispatch: turn the chosen schedule into the plain-Spanish message the field operator
(regador) gets on WhatsApp/SMS the night before, plus a structured version for SCADA/webhooks.

Sending is not wired up: a real send needs the WhatsApp Business API (or an SMS gateway) and the
operator's opt-in. This module produces the payload.
"""
from __future__ import annotations

from datetime import date

from .qubo_solver import WINDOWS

DIAS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]
MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]


def _runs(row: list[int]) -> list[tuple[str, str]]:
    """Merge contiguous on-windows into (start, end) pairs, e.g. [1,1,0,0] → [('00:00','12:00')]."""
    out, start = [], None
    for t, on in enumerate(row + [0]):
        if on and start is None:
            start = t
        elif not on and start is not None:
            out.append((WINDOWS[start].split("–")[0] + ":00", WINDOWS[t - 1].split("–")[1] + ":00"))
            start = None
    return [(a, "24:00" if b == "24:00" else b) for a, b in out]


def build_dispatch(result: dict, engine: str, plan_date: date | None = None) -> dict:
    plan_date = plan_date or date.fromisoformat(result.get("date") or date.today().isoformat())
    sched = result["solvers"][engine]["schedule"]
    base = result["solvers"]["baseline"]
    chosen = result["solvers"][engine]
    wells = []
    lines = [f"Plan de riego · {DIAS[plan_date.weekday()]} {plan_date.day} {MESES[plan_date.month - 1]}", ""]
    at_cap = chosen["water_m3"] >= result["quota_m3"] - min(q["volume_m3"] for q in result["parcels"])
    for p, row in zip(result["parcels"], sched):
        runs = _runs(row)
        on = sum(row)
        if runs:
            status = "on"
            text = "ENCENDER " + ", ".join(f"{a}–{b}" for a, b in runs)
            if on < p["k"]:
                text += " (riego parcial por cuota)" if at_cap else " (riego parcial)"
        else:
            status = "off"
            if p["k"] == 0:
                text = ("APAGADO hoy (cultivo fuera de temporada)" if p.get("kc", 1) == 0
                        else "APAGADO hoy (sin demanda de riego)")
            elif at_cap:
                text = "APAGADO hoy (cuota CONAGUA)"
            else:
                text = "APAGADO hoy (no conviene bombear hoy)"
        lines.append(f"{p.get('well', p['id'])} · {p.get('name', p['crop'])}: {text}")
        wells.append({"id": p["id"], "well": p.get("well"), "name": p.get("name"), "crop": p["crop"],
                      "status": status, "reason": text, "runs": runs, "windows_on": on, "windows_needed": p["k"],
                      "kc": p.get("kc"), "stage": p.get("stage")})
    saved = round(base["pump_cost_mxn"] - chosen["pump_cost_mxn"])
    lines += ["", f"Agua: {chosen['water_m3']:,.0f} de {result['quota_m3']:,.0f} m³ de la cuota diaria",
              f"Ahorro estimado vs. horario fijo: ${saved:,.0f} MXN"]
    return {"date": plan_date.isoformat(), "engine": engine, "message_es": "\n".join(lines), "wells": wells,
            "saved_mxn": saved,
            "send_at": "23:00 (día anterior)", "channel": "WhatsApp Business API / SMS (no conectado en la demo)"}


def _hour_runs(hourly: list[float]) -> list[tuple[str, str]]:
    """Contiguous pumping spans from hourly run fractions, e.g. [1,1,0.5,0,…] → [('00:00','02:30')]."""
    spans, start = [], None
    for h in range(25):
        f = hourly[h] if h < 24 else 0.0
        if f > 0 and start is None:
            start = h
        if start is not None and (f < 1 or h == 24):
            end = h + f if f > 0 else h
            if f > 0 or h > start:
                hh, mm = int(end), int(round((end - int(end)) * 60))
                spans.append((f"{start:02d}:00", f"{hh:02d}:{mm:02d}"))
            start = None
    return spans


def build_block_dispatch(plan: dict) -> dict:
    """WhatsApp/SMS text for a single-block plan (from backend.plan.plan_block)."""
    d = date.fromisoformat(plan["date"])
    f, a, o = plan["farm"], plan["agronomy"], plan["optimized"]
    lines = [f"Plan de riego · {DIAS[d.weekday()]} {d.day} {MESES[d.month - 1]}", f"{f['name']}", ""]
    if not a["in_season"]:
        lines.append(f"{f['well']}: APAGADO hoy (fuera de temporada de riego)")
        spans = []
    else:
        spans = _hour_runs(o["hourly"])
        txt = ", ".join(f"{s}–{e}" for s, e in spans) or "—"
        lines.append(f"{f['well']}: ENCENDER {txt} ({o['pump_hours']:.1f} h)")
        if plan["well_limited"]:
            lines.append("Aviso: el pozo no alcanza la demanda del cultivo hoy (bombeo 24 h).")
        elif plan["need_met_pct"] < 99.5:
            lines.append(f"Aviso: la cuota CONAGUA limita el riego al {plan['need_met_pct']:.0f}% de la demanda.")
    saved = round(plan["savings"]["mxn_day"])
    lines += ["", f"Agua: {o['water_m3']:,.0f} m³ (demanda del cultivo {a['need_m3']:,.0f} m³)",
              f"Ahorro vs. horario fijo 08:00: ${saved:,.0f} MXN"]
    return {"date": plan["date"], "message_es": "\n".join(lines), "spans": spans, "saved_mxn": saved,
            "send_at": "23:00 (día anterior)", "channel": "WhatsApp Business API / SMS (no conectado en la demo)"}
