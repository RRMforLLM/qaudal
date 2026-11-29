"""Head-to-head benchmark: every engine on identical QUBO instances, plus a district-scale run that
shows where the router switches from the exact solver to the quantum-inspired one.

    python -m backend.benchmarks                 # farm scale N = 12..32 (+ cached SV1 QAOA) and district scale
    python -m backend.benchmarks --sv1           # also run QAOA on AWS Braket SV1 for N = 28, 32 (billed, ~$1)
    python -m backend.benchmarks --qpu           # run the N=12 QAOA on the QPU in BRAKET_QPU_ARN (billed)
    python -m backend.benchmarks --cap 55 --et0 1.6 --pricing cfe9n --no-district

Ratio = net MXN of a schedule ÷ best upper bound proven by the MILP (equal to the optimum when the
MILP finishes, so ratios are exact at farm scale and conservative at district scale).
"raw" = engine output before the classical feasibility layer (`repair`).
"""
from __future__ import annotations

import argparse
import json
import time
from datetime import datetime
from pathlib import Path

import numpy as np

from . import qubo_solver as qs
from .data_pipeline import get_live_data

RESULTS = Path(__file__).resolve().parent.parent / "results"
SV1_CACHE = RESULTS / "sv1_cache.json"
BENCH_FILE = RESULTS / "benchmark.json"
DAYS_PER_MONTH = 30
SAAS_MXN_PER_HA_MONTH = 120.0  # assumed subscription price for the ROI card
ENGINES = ("baseline", "greedy", "exact", "sa", "sb", "qaoa")


def _load_sv1_cache() -> dict:
    return json.loads(SV1_CACHE.read_text()) if SV1_CACHE.exists() else {}


def _save_sv1_cache(n: int, entry: dict) -> None:
    cache = _load_sv1_cache()
    cache[str(n)] = entry
    RESULTS.mkdir(exist_ok=True)
    SV1_CACHE.write_text(json.dumps(cache, indent=1))


def _cached_sv1(n: int):
    """Cached SV1 result for this size, or (None, stale_entry) if it was made with an older formulation."""
    entry = _load_sv1_cache().get(str(n))
    if entry and entry.get("formulation") == qs.FORMULATION:
        return entry, None
    return None, entry


def trained_angles(live: dict, cap_pct: float, et0_mult: float, pricing: str) -> dict:
    """Train p=2 angles on the 12-qubit instance of the same scenario; transfer to larger N."""
    return qs.train_qaoa_angles(qs.build_instance(12, live, cap_pct, et0_mult, pricing))


def _row(inst, x, ref, x_raw=None, seconds=None) -> dict:
    m = qs.evaluate(inst, x)
    m["approx_ratio"] = m["net_value_mxn"] / ref if ref else None
    m["seconds"] = seconds
    if x_raw is not None:
        raw = qs.evaluate(inst, x_raw)
        m["raw"] = {k: raw[k] for k in ("qubo_energy", "net_value_mxn", "quota_overage_m3", "quota_compliant",
                                        "over_irrigated_windows")}
        m["raw"]["approx_ratio"] = raw["net_value_mxn"] / ref if ref else None
    return m


def _timed(f):
    t = time.time()
    r = f()
    return r, time.time() - t


def compare(n_qubits: int, live: dict, cap_pct: float = 100, et0_mult: float = 1.0, pricing: str = "cfe9n",
            qaoa_backend: str | None = "local", angles: dict | None = None, shots: int = 1000,
            exact_budget_s: float = 10.0) -> dict:
    """Run every engine on one farm-scale instance. qaoa_backend: 'local' | 'sv1' | 'qpu' | 'cache' | None."""
    inst = qs.build_instance(n_qubits, live, cap_pct, et0_mult, pricing)
    ex = qs.solve_exact(inst, time_limit=exact_budget_s)
    ref = ex["bound"] or ex["value"]

    solvers = {}
    x, dt = _timed(lambda: qs.solve_baseline(inst)); solvers["baseline"] = _row(inst, x, ref, seconds=dt)
    x, dt = _timed(lambda: qs.solve_greedy(inst)); solvers["greedy"] = _row(inst, x, ref, seconds=dt)
    solvers["exact"] = {**_row(inst, ex["x"], ref, seconds=ex["seconds"]), "proven_optimal": ex["proven_optimal"],
                        "gap": ex["gap"]}
    r, dt = _timed(lambda: qs.solve_sa(inst)); solvers["sa"] = _row(inst, r["x"], ref, r["raw"], dt)
    r, dt = _timed(lambda: qs.solve_sb(inst)); solvers["sb"] = _row(inst, r["x"], ref, r["raw"], dt)

    route = qs.solve_auto(inst, exact_budget_s=2.0)
    router = {"engine": route["engine"], "reason": route["reason"], "seconds": route["seconds"]}

    qaoa_info = None
    if qaoa_backend:
        try:
            r = qs.run_qaoa(inst, qaoa_backend, shots=shots, angles=angles)
            solvers["qaoa"] = _row(inst, qs.repair(inst, r["x"]), ref, r["x"], r["info"]["wall_s"])
            qaoa_info = {**r["info"], "source": "live"}
            if qaoa_backend == "sv1":
                _save_sv1_cache(n_qubits, {"timestamp": datetime.now().isoformat(timespec="minutes"),
                                           "formulation": qs.FORMULATION,
                                           "scenario": {"cap_pct": cap_pct, "et0_mult": et0_mult, "pricing": pricing},
                                           "solver": solvers["qaoa"], "info": qaoa_info})
        except Exception as e:  # unreachable backend / too many qubits → cached SV1 result if present
            cached, stale = _cached_sv1(n_qubits)
            if cached:
                solvers["qaoa"] = cached["solver"]
                qaoa_info = {**cached["info"], "source": "cached", "cached_at": cached["timestamp"],
                             "cached_scenario": cached["scenario"], "live_error": str(e)}
            else:
                msg = str(e)
                if stale:
                    msg = (f"The SV1 run from {stale['timestamp']} used an earlier model version "
                           f"({stale.get('formulation', 'v1')}), so it is not comparable. Rerun with `--sv1` (≈ $1.07).")
                qaoa_info = {"source": "unavailable", "error": msg, "n_qubits": n_qubits,
                             "statevector_bytes": 2 ** n_qubits * 16,
                             "stale_cost_usd": stale["info"].get("aws_cost_usd") if stale else None}

    return {
        "n_qubits": n_qubits,
        "formulation": qs.FORMULATION,
        "scenario": {"cap_pct": cap_pct, "et0_mult": et0_mult, "pricing": pricing},
        "date": inst.meta["date"],
        "parcels": [{**p, "k": int(inst.k[i]), "volume_m3": float(inst.volume[i]), "stress": inst.meta["stress"][i],
                     "kc": inst.meta["kc"][i], "stage": inst.meta["stage"][i], "etc_mm": inst.meta["etc_mm"][i],
                     "efficiency": inst.efficiency[i].tolist()} for i, p in enumerate(inst.parcels)],
        "windows": qs.WINDOWS,
        "window_prices_mxn_mwh": inst.prices.tolist(),
        "quota_m3": inst.q_max,
        "optimum": {"net_value_mxn": ref, "proven": ex["proven_optimal"],
                    "schedule": np.asarray(ex["x"]).reshape(-1, qs.T).tolist()},
        "qubo": {"rho": inst.meta["rho"], "lambda": inst.meta["lambda"], "q_target": inst.meta["q_target"],
                 "max_interference_m": inst.meta["max_interference_m"],
                 "max_interference_frac": inst.meta["max_interference_frac"]},
        "router": router,
        "solvers": solvers,
        "qaoa": qaoa_info,
        "business": business_metrics(inst, solvers, qaoa_info, router["engine"]),
    }


def business_metrics(inst, solvers: dict, qaoa_info, recommended: str) -> dict:
    base = solvers["baseline"]
    area = sum(p["area_ha"] for p in inst.parcels)
    out = {}
    for name, s in solvers.items():
        saved = base["pump_cost_mxn"] - s["pump_cost_mxn"]
        out[name] = {
            "pump_cost_saved_mxn_day": saved,
            "pump_cost_saved_pct": 100 * saved / base["pump_cost_mxn"] if base["pump_cost_mxn"] else 0.0,
            "pump_cost_saved_mxn_month": saved * DAYS_PER_MONTH,
            "aquifer_m3_saved_month": (base["water_m3"] - s["water_m3"]) * DAYS_PER_MONTH,
            "quota_compliance_pct": 100.0 * min(1.0, inst.q_max / s["water_m3"]) if s["water_m3"] else 100.0,
        }
    measured = bool(qaoa_info and qaoa_info.get("backend") == "sv1" and qaoa_info.get("aws_cost_usd"))
    cached, stale = _cached_sv1(inst.n)
    prev = (cached or stale or {}).get("info", {}).get("aws_cost_usd")
    if measured:
        sv1_usd = qaoa_info["aws_cost_usd"]
    elif prev:
        sv1_usd, measured = prev, True
    else:
        sv1_usd = qs.estimated_sv1_cost_usd(inst.n)
    saas_fee = SAAS_MXN_PER_HA_MONTH * area
    rec = solvers[recommended]
    saving = (base["pump_cost_mxn"] - rec["pump_cost_mxn"]) * DAYS_PER_MONTH
    out["economics"] = {
        "recommended_engine": recommended,
        "area_ha": area,
        "saas_fee_mxn_month": saas_fee,
        "engine_compute": "CPU, < 2 s per daily plan (≈ 0 MXN)",
        "quantum_lane_usd_per_run": sv1_usd,
        "quantum_lane_measured": measured,
        "quantum_lane_mxn_month": sv1_usd * qs.usd_mxn() * DAYS_PER_MONTH,
        "customer_saving_mxn_month": saving,
        "customer_roi_x": saving / saas_fee if saas_fee else None,
        "assumptions": f"SaaS {SAAS_MXN_PER_HA_MONTH:.0f} MXN/ha/month, one plan per day, {qs.usd_mxn()} MXN/USD (live), "
                       f"SV1 {qs.sv1_usd_per_min()} USD/min (AWS Price List)",
    }
    return out


def scaling_profile(live: dict, Ns=(12, 20, 28, 32)) -> list[dict]:
    """QAOA circuit resources per N (no simulation needed)."""
    out = []
    for n in Ns:
        inst = qs.build_instance(n, live)
        c = qs.qaoa_circuit(inst.Q, qs.DEFAULT_ANGLES["gammas"], qs.DEFAULT_ANGLES["betas"])
        out.append({"n_qubits": n, "depth": c.depth,
                    "two_qubit_gates": sum(1 for i in c.instructions if len(i.target) == 2),
                    "statevector_bytes": 2 ** n * 16, "local_ok": n <= qs.LOCAL_MAX_QUBITS})
    return out


def run_district(live: dict, cap_pct=60.0, et0_mult=1.0, pricing="cfe9n", wells=(25, 100, 250),
                 router_budget_s: float = 2.0, reference_budget_s: float = 10.0, verbose=True) -> list[dict]:
    """Synthetic district: where the exact solver stops proving optimality inside the router's time
    budget and the router hands off. Exact runs twice: with the router budget, and longer for reference."""
    out = []
    for w in wells:
        if verbose:
            print(f"  district {w} wells ({4 * w} variables) ...", flush=True)
        inst = qs.build_instance(0, live, cap_pct, et0_mult, pricing, parcels=qs.district_parcels(w))
        ex_r = qs.solve_exact(inst, time_limit=router_budget_s)
        ex_l = ex_r if ex_r["proven_optimal"] else qs.solve_exact(inst, time_limit=reference_budget_s)
        bounds = [e["bound"] for e in (ex_r, ex_l) if e["bound"]]
        ref = min(bounds) if bounds else max(e["value"] or 0 for e in (ex_r, ex_l))
        eng = {}
        for key, e in (("exact", ex_r), ("exact_long", ex_l)):
            eng[key] = {"ratio": (e["value"] / ref) if e["value"] else None, "seconds": e["seconds"],
                        "proven": e["proven_optimal"], "gap": e["gap"]}
        x, dt = _timed(lambda: qs.solve_greedy(inst))
        eng["greedy"] = {"ratio": qs.net_value(inst, x) / ref, "seconds": dt}
        r, dt = _timed(lambda: qs.solve_sb(inst))
        eng["sb"] = {"ratio": qs.net_value(inst, r["x"]) / ref, "seconds": dt}
        if inst.n <= 400:
            r, dt = _timed(lambda: qs.solve_sa(inst, sweeps=600, replicas=32))
            eng["sa"] = {"ratio": qs.net_value(inst, r["x"]) / ref, "seconds": dt}
        # Router decision exactly as qs.solve_auto makes it (exact within the router budget, else best incumbent)
        if ex_r["proven_optimal"]:
            router = {"engine": "exact", "reason": f"MILP proved optimality in {ex_r['seconds']:.1f} s"}
        else:
            cands = {k: eng[k]["ratio"] for k in ("exact", "sb", "sa") if k in eng and eng[k]["ratio"] is not None}
            best = max(cands, key=cands.get)
            router = {"engine": best, "reason": f"MILP not proven in {router_budget_s:.0f} s "
                                                f"({qs.fmt_gap(ex_r['gap'])}) → {best}"}
        out.append({"wells": w, "variables": inst.n, "bound_mxn": ref, "engines": eng, "router": router,
                    "router_budget_s": router_budget_s, "reference_budget_s": reference_budget_s})
    return out


BENCH_DAY = "2025-07-15"  # a real peak-season day (archived weather, CENACE prices and CFE July-2025 tariff)


def run_benchmark(cap_pct=60.0, et0_mult=1.0, pricing="cfe9n", use_sv1=False, use_qpu=False, day: str = BENCH_DAY,
                  Ns=(12, 20, 28, 32), district=True, verbose=True) -> dict:
    from datetime import date as _date
    live = get_live_data(_date.fromisoformat(day))
    tr = trained_angles(live, cap_pct, et0_mult, pricing)
    angles = {"gammas": tr["gammas"], "betas": tr["betas"]}
    runs = []
    for n in Ns:
        backend = "local" if n <= qs.LOCAL_MAX_QUBITS else ("sv1" if use_sv1 else "cache")
        if use_qpu and n == min(Ns):
            backend = "qpu"
        if verbose:
            print(f"  farm N={n:<2} (QAOA lane: {backend}) ...", flush=True)
        runs.append(compare(n, live, cap_pct, et0_mult, pricing, qaoa_backend=backend, angles=angles))
    prev = json.loads(BENCH_FILE.read_text()) if BENCH_FILE.exists() else {}
    result = {
        "timestamp": datetime.now().isoformat(timespec="minutes"),
        "formulation": qs.FORMULATION,
        "scenario": {"cap_pct": cap_pct, "et0_mult": et0_mult, "pricing": pricing, "date": live["date"]},
        "angles": angles, "training": tr,
        "data_sources": {"weather": next(iter(live["sites"].values()))["weather"]["source"],
                         "aquifers": live["aquifers"]["source"],
                         "cenace": next(iter(live["cenace"].values()), {}).get("source")},
        "runs": runs,
        "scaling": scaling_profile(live, Ns),
        "district": run_district(live, cap_pct, et0_mult, pricing, verbose=verbose) if district
                    else prev.get("district"),
    }
    RESULTS.mkdir(exist_ok=True)
    BENCH_FILE.write_text(json.dumps(result, indent=1))
    return result


def _fmt_bytes(b: float) -> str:
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if b < 1024:
            return f"{b:.0f} {unit}"
        b /= 1024
    return f"{b:.0f} PiB"


def print_report(res: dict) -> None:
    sc = res["scenario"]
    print(f"\nScenario: {sc.get('date')} · cap {sc['cap_pct']:.0f}% of demand, ET0 ×{sc['et0_mult']}, pricing {sc['pricing']}, "
          f"formulation {res['formulation']}  (data: {res['data_sources']})\n")
    hdr = f"{'N':>3} {'engine':<9} {'pump MXN':>9} {'saved':>7} {'water m³':>9} {'over':>6} {'need%':>6} " \
          f"{'ratio':>6} {'raw':>6} {'time':>7}  note"
    print(hdr); print("-" * len(hdr))
    for r in res["runs"]:
        for name in ENGINES:
            s = r["solvers"].get(name)
            if not s:
                if name == "qaoa" and r["qaoa"]:
                    print(f"{r['n_qubits']:>3} {'qaoa':<9} {'—':>9}  {r['qaoa'].get('error', '')[:90]}")
                continue
            b = r["business"].get(name, {})
            raw = s.get("raw", {}).get("approx_ratio")
            note = "← router" if name == r["router"]["engine"] else ""
            if name == "exact":
                note = ("proven optimal " if s.get("proven_optimal") else f"gap {s.get('gap')} ") + note
            if name == "qaoa":
                q = r["qaoa"]
                note = f"{q.get('device', '')} [{q['source']}]" + (f" ${q['aws_cost_usd']:.3f}" if q.get("aws_cost_usd") else "")
            sec = s.get("seconds")
            print(f"{r['n_qubits']:>3} {name:<9} {s['pump_cost_mxn']:>9.0f} {b.get('pump_cost_saved_pct', 0):>6.1f}% "
                  f"{s['water_m3']:>9.0f} {s['quota_overage_m3']:>6.0f} {s['need_met_pct']:>6.1f} "
                  f"{s['approx_ratio']:>6.3f} {'—' if raw is None else f'{raw:.3f}':>6} "
                  f"{'—' if sec is None else f'{sec:.2f}s':>7}  {note}")
        print()
    if res.get("district"):
        print("District scale (synthetic wells; ratio vs MILP upper bound, so a lower bound on true quality)")
        cols = ("exact", "exact_long", "sb", "sa", "greedy")
        print(f"{'wells':>5} {'vars':>5}  " + "  ".join(f"{e:>15}" for e in cols) + "  router")
        for d in res["district"]:
            cells = []
            for e in cols:
                v = d["engines"].get(e)
                cells.append(f"{v['ratio']:.3f} {v['seconds']:>6.1f}s" if v and v["ratio"] is not None else f"{'—':>15}")
            print(f"{d['wells']:>5} {d['variables']:>5}  " + "  ".join(f"{c:>15}" for c in cells) +
                  f"  {d['router']['engine']}  ({d['router']['reason']})")
        print()
    print(f"{'N':>3} {'depth':>6} {'2q gates':>9} {'statevector':>12}  QAOA local")
    for s in res["scaling"]:
        print(f"{s['n_qubits']:>3} {s['depth']:>6} {s['two_qubit_gates']:>9} {_fmt_bytes(s['statevector_bytes']):>12}  "
              f"{'yes' if s['local_ok'] else 'no → SV1'}")
    print(f"\nSaved to {BENCH_FILE}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cap", type=float, default=60.0, help="aquifer cap, %% of crop water demand")
    ap.add_argument("--et0", type=float, default=1.0, help="what-if heat multiplier on real ET0 (1 = as observed)")
    ap.add_argument("--pricing", choices=["cenace", "cfe9n"], default="cfe9n")
    ap.add_argument("--date", default=BENCH_DAY, help="plan date (past days use archived real data)")
    ap.add_argument("--sv1", action="store_true", help="run N > 20 QAOA on AWS Braket SV1 (billed)")
    ap.add_argument("--qpu", action="store_true", help="run the N=12 QAOA on the QPU in BRAKET_QPU_ARN (billed)")
    ap.add_argument("--no-district", action="store_true", help="skip the district-scale run (~45 s)")
    a = ap.parse_args()
    print("Running benchmark ...")
    print_report(run_benchmark(a.cap, a.et0, a.pricing, a.sv1, a.qpu, day=a.date, district=not a.no_district))


if __name__ == "__main__":
    main()
