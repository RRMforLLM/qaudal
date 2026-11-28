"""Solver-agnostic QUBO for pump scheduling under an aquifer extraction cap, plus a solver router.

Variables x[i,t] ∈ {0,1}: run the well of parcel i during six-hour window t (index i*T + t).

    H(x) = Σ (cost_it − value_it) x_it                  (MXN: pumping cost minus crop value of the water)
         + Σ_i ρ_i Σ_{t<t'} x_it x_it'                    (diminishing yield response; ρ_i = v̄_i/(k_i−½) makes
                                                          windows beyond the crop's need k_i unprofitable)
         + Σ_t Σ_{i<j} κ_ijt x_it x_jt                     (well interference, Theis: a neighbour pumping in the same
                                                          window deepens this well's drawdown and its pumping lift)
         + λ (Σ V_i x_it − Q_target)²                   (CONAGUA extraction cap; Q_target = Q_max − ½·V_min
                                                          puts the penalty minimum inside the feasible region)

The first three lines are exactly the business objective (−net MXN); only the cap is a penalty.
Crop demand uses FAO-56 seasonal Kc for the plan date; water reaching the crop uses the field's irrigation
method (FAO / Playán et al. 2005) with day vs night from live solar radiation; interference uses the Theis
solution with aquifer properties from CONAGUA's Meoqui-Delicias availability study (DR_0831).

Engines (all consume the same QUBO / objective):
  exact     HiGHS MILP (scipy) on the linearized objective — certifies the optimum when it finishes
  sa        simulated annealing (classical heuristic)
  sb        simulated bifurcation (quantum-inspired; the algorithm behind Toshiba SQBM+)
  qaoa      QAOA p=2 on Amazon Braket — quantum lane, benchmarked against the others
  auto      router: exact if proven within the time budget, else the best quantum-inspired/heuristic result
Baselines: daytime practice and a rule-based greedy scheduler.
"""
from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass, field

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp, minimize
from scipy.sparse import coo_matrix

FORMULATION = "v6-lagunera-hydraulics"
WINDOWS = ["00–06", "06–12", "12–18", "18–24"]
T = len(WINDOWS)
HOURS_PER_WINDOW = 24 // T
# Aquifer hydraulics for well interference (Theis), per CONAGUA aquifer code. Each well uses its own aquifer.
#  0831 Meoqui-Delicias: DR_0831 Tabla 6 flow cells, T = 0.0006 m²/s; storativity ≈ 0.001 over most of the plain
#       (CONAGUA 2020, as cited in a UNAM specialization thesis).
#  0523 Principal-Región Lagunera: DR_0523 §5.2 gives T = 0.079e-3 … 6.04e-3 and S = 9.936e-3 … 0.01245.
#       The report prints T in "m²/día", but its hydraulic conductivity (0.28e-5 … 6.37e-5 m/s) over ~100 m of
#       saturated alluvium implies T of order 1e-3 m²/s, so we read T as m²/s (inferred: likely a unit typo).
#       Geometric means of the published ranges: T = 6.9e-4 m²/s, S = 0.0111.
AQUIFER_HYDRAULICS = {
    "0831": {"T_m2s": 0.0006, "S": 0.001, "source": "CONAGUA DR_0831; CONAGUA 2020"},
    "0523": {"T_m2s": 6.9e-4, "S": 0.0111, "source": "CONAGUA DR_0523 (T units inferred as m²/s)"},
}
DEFAULT_AQUIFER = "0831"
# Wire-to-water pump efficiency 0.60: JMAS Chihuahua well survey, most pumps 50–69 %.
PUMP_EFFICIENCY = 0.60
DAY_RADIATION_WM2 = 50.0  # a window counts as daytime when mean shortwave radiation exceeds this
LOCAL_MAX_QUBITS = 20
SV1_MAX_QUBITS = 34
SV1_ARN = "arn:aws:braket:::device/quantum-simulator/amazon/sv1"
QPU_ARN = os.environ.get("BRAKET_QPU_ARN", "arn:aws:braket:us-west-1::device/qpu/rigetti/Cepheus-1-36Q")
SV1_MIN_BILLED_S = 3.0


def sv1_usd_per_min() -> float:
    """Live from the AWS Price List API (cached), see data_pipeline.fetch_sv1_price."""
    from .data_pipeline import fetch_sv1_price
    return fetch_sv1_price()["usd_per_min"]


def usd_mxn() -> float:
    """Live USD→MXN reference rate (cached), see data_pipeline.fetch_fx."""
    from .data_pipeline import fetch_fx
    return fetch_fx()["usd_mxn"]


def farm_parcels(farm_id: str | None = None) -> list[dict]:
    from .farm import load_farm
    return load_farm(farm_id)

# The farm (wells, crops, pumps, real fields, soil) is loaded from data/ — see backend/farm.py.
QUBIT_SCALES = {12: 3, 20: 5, 28: 7, 32: 8}


def district_parcels(n_wells: int, spacing_m: float = 500.0, seed: int = 7, farm_id: str | None = None) -> list[dict]:
    """Synthetic irrigation district: wells copied from the farm's templates (sizes and pumps jittered ±20 %)
    and laid out on a square grid with `spacing_m` between wells, centred on the Delicias plain."""
    rng = np.random.default_rng(seed)
    out = []
    templates = farm_parcels(farm_id)
    side = math.ceil(math.sqrt(n_wells))
    lat0, lon0 = templates[0]["lat"], templates[0]["lon"]
    for w in range(n_wells):
        tpl = templates[rng.integers(len(templates))]
        j = lambda v: float(v * rng.uniform(0.8, 1.2))
        r, c = divmod(w, side)
        lat = lat0 + (r - side / 2) * spacing_m / 111_320
        lon = lon0 + (c - side / 2) * spacing_m / (111_320 * math.cos(math.radians(lat0)))
        out.append({**tpl, "id": f"W{w + 1:03d}", "lat": lat, "lon": lon, "geometry": None,
                    "area_ha": round(j(tpl["area_ha"])), "flow_m3h": round(j(tpl["flow_m3h"])),
                    "pump_kw": round(j(tpl["pump_kw"]), 1),
                    "value_mxn_m3": None if tpl.get("value_mxn_m3") is None else round(j(tpl["value_mxn_m3"]), 2)})
    return out


def _distances_m(parcels: list[dict]) -> np.ndarray:
    lat = np.radians([p["lat"] for p in parcels]); lon = np.radians([p["lon"] for p in parcels])
    dlat = lat[:, None] - lat[None, :]; dlon = lon[:, None] - lon[None, :]
    a = np.sin(dlat / 2) ** 2 + np.cos(lat[:, None]) * np.cos(lat[None, :]) * np.sin(dlon / 2) ** 2
    return 2 * 6_371_000 * np.arcsin(np.sqrt(a))


def theis_drawdown(Q_m3s: np.ndarray, r_m: np.ndarray, t_s: float, T_m2s=None, S=None) -> np.ndarray:
    """Drawdown (m) at distance r after pumping Q for t seconds: s = Q/(4πT)·W(u), u = r²S/(4Tt).
    T and S may be scalars or arrays broadcastable to r (e.g. per observing well)."""
    from scipy.special import exp1
    h = AQUIFER_HYDRAULICS[DEFAULT_AQUIFER]
    T_m2s = h["T_m2s"] if T_m2s is None else T_m2s
    S = h["S"] if S is None else S
    u = np.maximum(r_m, 1.0) ** 2 * S / (4 * T_m2s * t_s)
    return Q_m3s / (4 * math.pi * T_m2s) * np.where(u < 50, exp1(np.minimum(u, 50)), 0.0)


# --------------------------------------------------------------------------- instance

@dataclass
class Instance:
    parcels: list
    value: np.ndarray      # (P, T) MXN
    cost: np.ndarray       # (P, T) MXN
    volume: np.ndarray     # (P,) m³ per window
    energy_kwh: np.ndarray # (P,) kWh per window
    k: np.ndarray          # (P,) windows needed
    rho: np.ndarray        # (P,) MXN diminishing-return coefficient
    kappa: np.ndarray      # (T, P, P) symmetric MXN interference cost, zero diagonal
    q_max: float           # m³
    Q: np.ndarray          # (N, N) upper-triangular QUBO, MXN
    const: float
    prices: np.ndarray     # (P, T) MXN/MWh
    efficiency: np.ndarray # (P, T)
    meta: dict = field(default_factory=dict)

    @property
    def n(self) -> int:
        return self.Q.shape[0]


def _window_mean(hourly, t):
    return float(np.mean(hourly[t * HOURS_PER_WINDOW:(t + 1) * HOURS_PER_WINDOW]))


def build_instance(n_qubits: int, live: dict, cap_pct: float = 100.0, et0_mult: float = 1.0,
                   pricing: str = "cfe9n", parcels: list | None = None) -> Instance:
    """n_qubits ∈ {12, 20, 28, 32} picks the farm's first 3/5/7/8 wells; pass `parcels` for a district instance.
    `live` is data_pipeline.get_live_data(day); et0_mult is a what-if heat multiplier (1.0 = real weather)."""
    from datetime import date
    from .farm import METHOD_EFFICIENCY, kc_on
    if parcels is None:
        if n_qubits not in QUBIT_SCALES:
            raise ValueError(f"n_qubits must be one of {sorted(QUBIT_SCALES)}")
        farm = farm_parcels(live.get("farm_id"))
        n_units = QUBIT_SCALES[n_qubits]
        # A single-block farm has one unit; benchmark instances are synthetic wells built from its real specs.
        parcels = farm[:n_units] if len(farm) >= n_units else district_parcels(n_units, farm_id=live.get("farm_id"))
    day = date.fromisoformat(live["date"])
    P = len(parcels)
    value = np.zeros((P, T)); cost = np.zeros((P, T)); prices = np.zeros((P, T)); eff = np.zeros((P, T))
    volume = np.zeros(P); energy = np.zeros(P); k = np.zeros(P, dtype=int); stress = np.zeros(P)
    kc = np.zeros(P); stage = [""] * P; etc_mm = np.zeros(P)

    for i, p in enumerate(parcels):
        site = live["sites"][p["site"]]
        w = live.get("well_weather", {}).get(p["id"]) or site["weather"]  # field-level weather when available
        zone_prices = live["cenace"].get(site.get("cenace_zone") or "", {}).get("prices")
        hourly_price = live["cfe_9n"]["prices"] if (pricing == "cfe9n" or not zone_prices) else zone_prices
        sm_vals = [x for x in w["soil_moisture"] if x is not None]
        sm = float(np.mean(sm_vals)) if sm_vals else p["wp"]
        stress[i] = float(np.clip((p["fc"] - sm) / (p["fc"] - p["wp"]), 0.2, 1.0))  # SoilGrids, per field
        kc[i], stage[i] = kc_on(p["crop"], day, live.get("frost", {}).get(p["site"]),
                                (p.get("practice") or {}).get("season"))
        method = METHOD_EFFICIENCY[p.get("irrigation_method", "drip")]
        volume[i] = p["flow_m3h"] * HOURS_PER_WINDOW
        energy[i] = p["pump_kw"] * HOURS_PER_WINDOW
        rad = w.get("radiation") or [0.0] * 24
        for t in range(T):
            eff[i, t] = method["day"] if _window_mean(rad, t) > DAY_RADIATION_WM2 else method["night"]
            prices[i, t] = _window_mean(hourly_price, t)
            value[i, t] = (p["value_mxn_m3"] or 0.0) * volume[i] * eff[i, t] * stress[i] * (kc[i] > 0)
            cost[i, t] = energy[i] * prices[i, t] / 1000
        etc_mm[i] = sum(w["et0"]) * et0_mult * kc[i]                       # FAO-56: ETc = Kc · ET0
        demand_m3 = etc_mm[i] * p["area_ha"] * 10 / float(eff[i].mean())   # 1 mm·ha = 10 m³, gross of losses
        k[i] = int(np.clip(round(demand_m3 / volume[i]), 0, T))

    # "Always meet crop need": without a grower crop value, each needed window is worth more than any pumping
    # cost (B = 20 × the dearest window), so every engine delivers the need and only chooses the cheapest hours.
    meet_need = np.array([p.get("value_mxn_m3") is None for p in parcels])
    if meet_need.any():
        B = 20.0 * float(cost.max() or 1.0)
        value[meet_need] = (B * eff[meet_need]) * (kc[meet_need] > 0)[:, None]

    # Theis interference: extra lift on well i while j pumps in the same 6-h window → extra energy cost
    Qs = np.array([p["flow_m3h"] for p in parcels]) / 3600
    aq = [p.get("aquifer") or live["sites"][p["site"]]["aquifer"] for p in parcels]
    hyd = [AQUIFER_HYDRAULICS.get(a, AQUIFER_HYDRAULICS[DEFAULT_AQUIFER]) for a in aq]
    T_i = np.array([h["T_m2s"] for h in hyd])[:, None]   # aquifer under the observing well i
    S_i = np.array([h["S"] for h in hyd])[:, None]
    s_ij = theis_drawdown(Qs[None, :], _distances_m(parcels), HOURS_PER_WINDOW * 3600, T_i, S_i)  # at i from j
    np.fill_diagonal(s_ij, 0.0)
    head = PUMP_EFFICIENCY * np.array([p["pump_kw"] for p in parcels]) * 1000 / (1000 * 9.81 * Qs)  # m
    frac = s_ij / head[:, None]                                                   # extra energy fraction for i
    kappa = np.stack([cost[:, t][:, None] * frac + (cost[:, t][:, None] * frac).T for t in range(T)])

    q_max = cap_pct / 100 * float(np.sum(k * volume))
    vk = volume / 1000  # thousand m³ keeps λ well-conditioned
    q_target = q_max - 0.5 * float(volume.min())
    qk = q_target / 1000
    net = value - cost
    rho = np.where(k > 0, value.mean(axis=1) / np.maximum(k - 0.5, 0.5), 0.0)
    lam = 2.0 * max(float(np.abs(net).max()), 1.0) / float(vk.min()) ** 2

    N = P * T
    vN = np.repeat(vk, T)
    Q = np.triu(2 * lam * np.outer(vN, vN), 1)                       # cap penalty, all pairs
    Q[np.diag_indices(N)] = (cost - value).ravel() + lam * (vN ** 2 - 2 * qk * vN)
    pi, pj = np.triu_indices(T, 1)
    for i in range(P):                                                # diminishing returns
        Q[i * T + pi, i * T + pj] += rho[i]
    for t in range(T):                                                # interference
        a, b = np.nonzero(np.triu(kappa[t], 1) > 1e-9)
        Q[a * T + t, b * T + t] += kappa[t][a, b]
    const = lam * qk ** 2

    return Instance(parcels=parcels, value=value, cost=cost, volume=volume, energy_kwh=energy, k=k, rho=rho,
                    kappa=kappa, q_max=q_max, Q=Q, const=const, prices=prices, efficiency=eff,
                    meta={"rho": rho.tolist(), "lambda": lam, "q_target": q_target, "stress": stress.tolist(),
                          "kc": kc.tolist(), "stage": stage, "etc_mm": etc_mm.tolist(), "date": live["date"],
                          "cap_pct": cap_pct, "et0_mult": et0_mult, "pricing": pricing,
                          "max_interference_m": float(s_ij.max()) if P > 1 else 0.0,
                          "max_interference_frac": float(frac.max()) if P > 1 else 0.0,
                          "formulation": FORMULATION})


def energy(inst: Instance, x: np.ndarray) -> float:
    x = np.asarray(x, dtype=float)
    return float(x @ inst.Q @ x + inst.const)


def _interference(inst: Instance, X: np.ndarray) -> float:
    return float(sum(X[:, t] @ inst.kappa[t] @ X[:, t] for t in range(T)) / 2)


def net_value(inst: Instance, x) -> float:
    """Business objective: crop value (diminishing returns) − pumping cost − well interference, MXN."""
    X = np.asarray(x, dtype=int).reshape(len(inst.parcels), T)
    s = X.sum(1)
    return float(np.sum(X * (inst.value - inst.cost)) - np.sum(inst.rho * s * (s - 1) / 2)
                 - _interference(inst, X))


def evaluate(inst: Instance, x) -> dict:
    """Business metrics of a schedule."""
    X = np.asarray(x, dtype=int).reshape(len(inst.parcels), T)
    s = X.sum(1)
    water = float(np.sum(s * inst.volume))
    delivered = np.minimum(s, inst.k)
    interf = _interference(inst, X)
    pump_cost = float(np.sum(X * inst.cost)) + interf
    kwh = float(np.sum(s * inst.energy_kwh))
    return {
        "schedule": X.tolist(),
        "qubo_energy": energy(inst, X.ravel()),
        "pump_cost_mxn": pump_cost,
        "interference_mxn": interf,
        "energy_kwh": kwh,
        "mxn_per_kwh": pump_cost / kwh if kwh else 0.0,
        "water_m3": water,
        "effective_water_m3": float(np.sum(X * inst.efficiency * inst.volume[:, None])),
        "quota_m3": inst.q_max,
        "quota_overage_m3": max(0.0, water - inst.q_max),
        "quota_compliant": water <= inst.q_max + 1e-6,
        "need_met_pct": 100 * float(delivered.sum() / inst.k.sum()) if inst.k.sum() else 100.0,
        "over_irrigated_windows": int(np.maximum(s - inst.k, 0).sum()),
        "crop_value_mxn": float(np.sum(X * inst.value) - np.sum(inst.rho * s * (s - 1) / 2)),
        "net_value_mxn": net_value(inst, X),
    }


# --------------------------------------------------------------------------- baselines

def solve_baseline(inst: Instance) -> np.ndarray:
    """Common practice: start pumps in the morning, run through the day, no quota awareness."""
    X = np.zeros((len(inst.parcels), T), dtype=int)
    order = [1, 2, 3, 0]
    for i, k in enumerate(inst.k):
        X[i, order[:k]] = 1
    return X.ravel()


def solve_greedy(inst: Instance) -> np.ndarray:
    """Rule-based scheduler: highest-value crops first, cheapest/most efficient windows, stop at the cap."""
    X = np.zeros((len(inst.parcels), T), dtype=int)
    used = 0.0
    net = inst.value - inst.cost
    priority = lambda i: (-(inst.parcels[i].get("value_mxn_m3") or 0.0), -int(inst.k[i]))  # value, else biggest need
    for i in sorted(range(len(inst.parcels)), key=priority):
        for t in np.argsort(-net[i])[:inst.k[i]]:
            if used + inst.volume[i] <= inst.q_max and net[i, t] > 0:
                X[i, t] = 1
                used += inst.volume[i]
    return X.ravel()


# --------------------------------------------------------------------------- classical feasibility layer

def _marginals(inst: Instance, X: np.ndarray, net: np.ndarray):
    """Exact change in net MXN for switching each (i,t) on (gain) or off (loss)."""
    s = X.sum(1)[:, None]
    inter = np.stack([inst.kappa[t] @ X[:, t] for t in range(T)], axis=1)  # (P, T)
    gain = net - inst.rho[:, None] * s - inter
    loss = net - inst.rho[:, None] * (s - 1) - inter
    return gain, loss


def repair(inst: Instance, x) -> np.ndarray:
    """Make any solver's output feasible and locally optimal (the classical half of the hybrid loop).

    1. Drop windows with negative marginal value.  2. While over the cap, drop the window with the lowest
    marginal value per m³.  3. Fill leftover quota with the best positive-marginal windows that fit.
    """
    X = np.asarray(x, dtype=int).reshape(len(inst.parcels), T).copy()
    net = inst.value - inst.cost
    V = inst.volume[:, None] * np.ones((1, T))
    while True:
        _, loss = _marginals(inst, X, net)
        loss = np.where(X == 1, loss, np.inf)
        i, t = np.unravel_index(np.argmin(loss), loss.shape)
        if loss[i, t] >= 0:
            break
        X[i, t] = 0
    while float(np.sum(X.sum(1) * inst.volume)) > inst.q_max + 1e-6:
        _, loss = _marginals(inst, X, net)
        r = np.where(X == 1, loss / V, np.inf)
        X[np.unravel_index(np.argmin(r), r.shape)] = 0
    while True:
        gain, _ = _marginals(inst, X, net)
        room = inst.q_max - float(np.sum(X.sum(1) * inst.volume))
        r = np.where((X == 0) & (V <= room + 1e-6) & (gain > 0), gain / V, -np.inf)
        i, t = np.unravel_index(np.argmax(r), r.shape)
        if not np.isfinite(r[i, t]):
            break
        X[i, t] = 1
    return X.ravel()


# --------------------------------------------------------------------------- engines

def solve_exact(inst: Instance, time_limit: float = 10.0) -> dict:
    """HiGHS MILP on the exact business objective. Quadratic terms all have positive cost, so the
    linearization y_ab ≥ x_a + x_b − 1 (y ≥ 0) is exact. Returns the incumbent and the proven bound."""
    t0 = time.time()
    n = inst.n
    c_lin = -(inst.value - inst.cost).ravel()
    pairs, coef = [], []
    pi, pj = np.triu_indices(T, 1)
    for i in range(len(inst.parcels)):
        for a, b in zip(i * T + pi, i * T + pj):
            pairs.append((a, b)); coef.append(inst.rho[i])
    for t in range(T):
        a, b = np.nonzero(np.triu(inst.kappa[t], 1))
        for u, v in zip(a, b):
            pairs.append((u * T + t, v * T + t)); coef.append(inst.kappa[t][u, v])
    m = len(pairs)
    c = np.concatenate([c_lin, np.array(coef)])
    rows, cols, vals = [], [], []
    for r, (a, b) in enumerate(pairs):          # x_a + x_b − y ≤ 1
        rows += [r, r, r]; cols += [a, b, n + r]; vals += [1, 1, -1]
    A_pairs = coo_matrix((vals, (rows, cols)), shape=(m, n + m))
    A_cap = np.concatenate([np.repeat(inst.volume, T), np.zeros(m)])[None, :]
    cons = [LinearConstraint(A_cap, -np.inf, inst.q_max)]
    if m:
        cons.append(LinearConstraint(A_pairs, -np.inf, 1))
    res = milp(c, constraints=cons, integrality=np.r_[np.ones(n), np.zeros(m)],
               bounds=Bounds(0, 1), options={"time_limit": time_limit, "disp": False})
    out = {"seconds": time.time() - t0, "proven_optimal": res.status == 0, "status": res.message, "x": None,
           "value": None, "bound": None, "gap": None}
    if res.x is not None:
        x = np.round(res.x[:n]).astype(int)
        out["x"] = x
        out["value"] = net_value(inst, x)
        bound = getattr(res, "mip_dual_bound", None)
        out["bound"] = -bound if bound is not None else (out["value"] if res.status == 0 else None)
        g = getattr(res, "mip_gap", None)
        out["gap"] = 0.0 if res.status == 0 else g
    return out


def _best_repaired(inst: Instance, X: np.ndarray, top: int = 8) -> dict:
    """Repair the `top` lowest-energy replicas and keep the best feasible schedule."""
    E = np.einsum("ri,ij,rj->r", X, inst.Q, X)
    order = np.argsort(E)
    raw = X[order[0]].astype(int)
    fixed = [repair(inst, X[r]) for r in order[:top]]
    best = max(fixed, key=lambda x: net_value(inst, x))
    return {"x": best, "raw": raw}


def solve_sa(inst: Instance, sweeps: int = 1500, replicas: int = 64, seed: int = 0) -> dict:
    """Vectorized single-flip Metropolis simulated annealing over many replicas."""
    rng = np.random.default_rng(seed)
    Q = inst.Q
    n = inst.n
    S = Q + Q.T
    np.fill_diagonal(S, 0.0)
    diag = np.diag(Q)
    x = rng.integers(0, 2, size=(replicas, n)).astype(float)
    field_ = x @ S
    scale = float(np.abs(Q).max())
    temps = np.geomspace(2.0 * scale, 1e-3 * scale, sweeps)
    E = np.einsum("ri,ij,rj->r", x, Q, x)
    best_x, best_E = x.copy(), E.copy()
    for Tk in temps:
        for k in rng.permutation(n):
            d = (1 - 2 * x[:, k]) * (diag[k] + field_[:, k])
            accept = (d <= 0) | (rng.random(replicas) < np.exp(-np.clip(d, 0, None) / Tk))
            if accept.any():
                sgn = np.where(accept, 1 - 2 * x[:, k], 0.0)
                x[:, k] += sgn
                field_ += sgn[:, None] * S[k][None, :]
                E += np.where(accept, d, 0.0)
                better = E < best_E
                best_E = np.where(better, E, best_E)
                best_x[better] = x[better]
    return _best_repaired(inst, best_x.astype(int))


def solve_sb(inst: Instance, steps: int = 2000, replicas: int = 64, dt: float = 0.25, seed: int = 0) -> dict:
    """Simulated bifurcation (Goto et al., Sci. Adv. 2021) — the quantum-inspired algorithm behind
    Toshiba SQBM+. Oscillators x_i bifurcate to ±1 as the pump a(t) ramps 0→1; walls clamp |x| ≤ 1.
    Half the replicas run ballistic SB (bSB), half discrete SB (dSB, couples through sign(x)).
    Linear fields use an auxiliary oscillator pinned to +1."""
    rng = np.random.default_rng(seed)
    Q = inst.Q
    n = inst.n
    Qs = (Q + Q.T) / 2
    np.fill_diagonal(Qs, 0.0)
    # x = (1+s)/2, s ∈ {±1}:  E = ¼ sᵀQs s + ½ (diag Q + Qs·1)ᵀ s + const  →  SB maximizes ½ sᵀJs + hᵀs
    J = -Qs / 2
    h = -(np.diag(Q) + Qs.sum(1)) / 2
    m = n + 1
    Jx = np.zeros((m, m))
    Jx[:n, :n] = J
    Jx[:n, n] = Jx[n, :n] = h
    c0 = 0.5 / (math.sqrt(m) * math.sqrt(float(np.sum(Jx ** 2)) / (m * (m - 1))))
    x = rng.uniform(-0.1, 0.1, size=(replicas, m))
    y = rng.uniform(-0.1, 0.1, size=(replicas, m))
    discrete = (np.arange(replicas) % 2 == 1)[:, None]
    x[:, n] = 1.0; y[:, n] = 0.0
    for a in np.linspace(0, 1, steps):
        y += dt * (-(1.0 - a) * x + c0 * (np.where(discrete, np.sign(x), x) @ Jx))
        x += dt * y
        wall = np.abs(x) > 1
        x = np.where(wall, np.sign(x), x)
        y = np.where(wall, 0.0, y)
        x[:, n] = 1.0; y[:, n] = 0.0
    s = np.sign(x[:, :n]); s[s == 0] = 1
    return _best_repaired(inst, ((1 + s) / 2).astype(int))


def fmt_gap(gap) -> str:
    if gap is None:
        return "no incumbent"
    return "gap > 100 %" if gap > 1 else f"gap {100 * gap:.1f} %"


def solve_auto(inst: Instance, exact_budget_s: float = 2.0) -> dict:
    """Router: try the exact MILP within a time budget; if it cannot prove optimality, run the
    quantum-inspired and heuristic engines and keep the best feasible schedule (MILP incumbent included)."""
    t0 = time.time()
    ex = solve_exact(inst, time_limit=exact_budget_s)
    if ex["proven_optimal"]:
        return {"x": ex["x"], "engine": "exact", "reason": f"MILP proved optimality in {ex['seconds']:.2f} s",
                "seconds": time.time() - t0, "exact": ex}
    cands = {"sb": solve_sb(inst)["x"]}
    if inst.n <= 200:  # SA's Python sweep loop is too slow to be worth it beyond this size
        cands["sa"] = solve_sa(inst, sweeps=600, replicas=32)["x"]
    if ex["x"] is not None:
        cands["exact"] = repair(inst, ex["x"])
    best = max(cands, key=lambda k: net_value(inst, cands[k]))
    why = (f"MILP not proven within {exact_budget_s:.0f} s ({fmt_gap(ex['gap'])}); "
           f"best of {', '.join(cands)} → {best}")
    return {"x": cands[best], "engine": best, "reason": why, "seconds": time.time() - t0, "exact": ex}


def _all_energies(Q: np.ndarray, chunk_bits: int = 16) -> np.ndarray:
    """QUBO energy (without constant) of every bitstring; bit q of index b is (b >> q) & 1."""
    n = Q.shape[0]
    out = np.empty(2 ** n)
    chunk = 2 ** min(n, chunk_bits)
    shifts = np.arange(n)
    for start in range(0, 2 ** n, chunk):
        b = np.arange(start, start + chunk)
        X = ((b[:, None] >> shifts) & 1).astype(np.float64)
        out[start:start + chunk] = np.einsum("bi,ij,bj->b", X, Q, X)
    return out


# --------------------------------------------------------------------------- QAOA (quantum lane)

def to_ising(Q: np.ndarray):
    """x = (1 − z)/2  →  H = Σ h_i z_i + Σ_{i<j} J_ij z_i z_j + offset."""
    n = Q.shape[0]
    h = np.zeros(n)
    J = {}
    offset = 0.0
    for i in range(n):
        h[i] -= Q[i, i] / 2
        offset += Q[i, i] / 2
        for j in range(i + 1, n):
            if Q[i, j] != 0:
                J[(i, j)] = Q[i, j] / 4
                h[i] -= Q[i, j] / 4
                h[j] -= Q[i, j] / 4
                offset += Q[i, j] / 4
    return h, J, offset


def ising_scale(Q: np.ndarray) -> float:
    h, J, _ = to_ising(Q)
    return max(np.abs(h).max(), max((abs(v) for v in J.values()), default=0.0))


def qaoa_circuit(Q: np.ndarray, gammas, betas):
    from braket.circuits import Circuit
    h, J, _ = to_ising(Q)
    s = ising_scale(Q)
    n = Q.shape[0]
    c = Circuit()
    for q in range(n):
        c.h(q)
    for g, b in zip(gammas, betas):
        for (i, j), v in J.items():
            c.zz(i, j, 2 * g * v / s)
        for q in range(n):
            if h[q] != 0:
                c.rz(q, 2 * g * h[q] / s)
        for q in range(n):
            c.rx(q, 2 * b)
    return c


def _statevector_qaoa(cost_diag: np.ndarray, n: int, gammas, betas) -> np.ndarray:
    psi = np.full(2 ** n, 1 / math.sqrt(2 ** n), dtype=np.complex128)
    for g, b in zip(gammas, betas):
        psi *= np.exp(-1j * g * cost_diag)
        cb, sb = math.cos(b), math.sin(b)
        psi = psi.reshape((2,) * n)
        for ax in range(n):
            psi = cb * psi - 1j * sb * np.flip(psi, axis=ax)
        psi = psi.reshape(-1)
    return np.abs(psi) ** 2


def train_qaoa_angles(inst: Instance, p: int = 2, alpha: float = 0.2, maxiter: int = 120):
    """Optimize CVaR_α of the energy on an exact numpy statevector (N ≤ LOCAL_MAX_QUBITS)."""
    n = inst.n
    E = _all_energies(inst.Q)
    # Ising energy / scale, so angles are comparable across instances (same as the circuit).
    s = ising_scale(inst.Q)
    _, _, offset = to_ising(inst.Q)
    cost_diag = (E - offset) / s
    order = np.argsort(E)
    E_sorted = E[order]

    def cvar(params):
        probs = _statevector_qaoa(cost_diag, n, params[:p], params[p:])[order]
        cum = np.cumsum(probs)
        m = cum <= alpha
        m[np.argmax(~m)] = True
        w = probs * m
        return float(np.dot(w, E_sorted) / w.sum())

    best = None
    for scale in (0.4, 0.8, 1.2):
        ramp = np.linspace(1, p, p) / p
        x0 = np.concatenate([scale * ramp, scale * ramp[::-1] * 0.8])
        r = minimize(cvar, x0, method="COBYLA", options={"maxiter": maxiter, "rhobeg": 0.2})
        if best is None or r.fun < best.fun:
            best = r
    gam, bet = best.x[:p].tolist(), best.x[p:].tolist()
    probs = _statevector_qaoa(cost_diag, n, gam, bet)
    b_opt = int(order[0])
    return {"gammas": gam, "betas": bet, "cvar": float(best.fun), "p_optimal": float(probs[b_opt]),
            "evaluations": int(best.nfev)}


DEFAULT_ANGLES = {"gammas": [0.45, 0.9], "betas": [0.75, 0.35]}


def aws_available() -> bool:
    try:
        import boto3
        return boto3.Session().get_credentials() is not None
    except Exception:
        return False


def run_qaoa(inst: Instance, backend: str = "local", shots: int = 1000, angles: dict | None = None) -> dict:
    """Sample a p=2 QAOA circuit on Braket. backend ∈ {'local', 'sv1', 'qpu'}."""
    if backend not in ("local", "sv1", "qpu"):
        raise RuntimeError(f"{inst.n} qubits needs a {2**inst.n*16/2**30:.0f} GiB statevector — beyond a laptop. "
                           "Run on AWS Braket SV1 (`python -m backend.benchmarks --sv1`); no cached SV1 result yet.")
    n = inst.n
    t0 = time.time()
    trained = None
    if angles is None:
        if n <= LOCAL_MAX_QUBITS:
            trained = train_qaoa_angles(inst)
            angles = {"gammas": trained["gammas"], "betas": trained["betas"]}
        else:
            angles = DEFAULT_ANGLES
    circ = qaoa_circuit(inst.Q, angles["gammas"], angles["betas"])
    info = {"backend": backend, "n_qubits": n, "shots": shots, "angles": angles, "trained": trained,
            "depth": circ.depth, "two_qubit_gates": sum(1 for ins in circ.instructions if len(ins.target) == 2),
            "statevector_bytes": 2 ** n * 16}

    if backend == "local":
        if n > LOCAL_MAX_QUBITS:
            raise RuntimeError(f"{n} qubits needs {2**n*16/2**30:.0f} GiB of statevector; use SV1.")
        from braket.devices import LocalSimulator
        device = LocalSimulator("braket_sv")
        circ_m = circ.copy()
        result = device.run(circ_m, shots=shots).result()
        info["device"] = "Braket LocalSimulator (braket_sv)"
    else:
        if not aws_available():
            raise RuntimeError("AWS credentials not found; run `aws configure` (region us-east-1).")
        from braket.aws import AwsDevice
        arn = SV1_ARN if backend == "sv1" else QPU_ARN
        if backend == "sv1" and n > SV1_MAX_QUBITS:
            raise RuntimeError(f"SV1 supports up to {SV1_MAX_QUBITS} qubits.")
        device = AwsDevice(arn)
        task = device.run(circ, shots=shots)
        result = task.result()
        info["device"] = device.name
        info["task_arn"] = task.id

    counts = result.measurement_counts
    best_x, best_e = None, math.inf
    tot = 0.0
    for bits, c in counts.items():
        x = np.array([int(ch) for ch in bits[:n]], dtype=int)
        e = energy(inst, x)
        tot += e * c
        if e < best_e:
            best_e, best_x = e, x
    info["mean_energy"] = tot / shots
    info["distinct_samples"] = len(counts)
    info["wall_s"] = time.time() - t0

    sim_s = None
    try:
        sim_s = result.additional_metadata.simulatorMetadata.executionDuration / 1000
    except Exception:
        pass
    if backend == "sv1":
        billed = max(SV1_MIN_BILLED_S, sim_s or info["wall_s"])
        info["sim_seconds"] = sim_s
        info["aws_cost_usd"] = billed / 60 * sv1_usd_per_min()
    elif backend == "qpu":
        info["aws_cost_usd"] = None  # see the Braket pricing page for the selected QPU
    else:
        info["aws_cost_usd"] = 0.0
    return {"x": best_x, "info": info}


def estimated_sv1_cost_usd(n_qubits: int) -> float:
    """SV1 cost estimate for one 1000-shot p=2 run, fitted to measured runs on 2026-11-28
    (28 qubits: 35 s, 32 qubits: 822 s → ×2.2 per qubit), with the 3 s minimum billing."""
    seconds = max(SV1_MIN_BILLED_S, 35.0 * 2.2 ** (n_qubits - 28))
    return seconds / 60 * sv1_usd_per_min()
