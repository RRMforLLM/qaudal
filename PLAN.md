# Revised plan — Chihuahua Irrigation & Aquifer Quota Optimizer (QUBO / QAOA)

> **Update 2026-11-28 (v2), pivot to a solver-agnostic QUBO engine.** QAOA trailed simulated annealing,
> so the product now ships classical and quantum-inspired engines and keeps QAOA as a benchmark lane:
> - Added well-interference coupling (κ), so the problem no longer splits per parcel.
> - The exact optimum now comes from a HiGHS MILP with exact linearization, replacing enumeration.
> - Added simulated bifurcation (quantum-inspired; ensemble of ballistic and discrete variants).
> - Added an automatic router: MILP with a 2 s budget, otherwise the best of SB, SA and the MILP incumbent.
> - Added a district-scale benchmark (25/100/250 synthetic wells). The router switches to SB at 250 wells.
> - The UI and README are reframed accordingly.
> - The SV1 results from v1 are stale because the formulation changed. A rerun costs ≈ $1.07.
>
> The table below documents the v1 changes from `gemini-plan.md`.

Supersedes `gemini-plan.md` (kept for reference). Changes are driven by live endpoint probes on 2026-11-28
and by hardware limits (8 GB laptop, Python 3.14 too new for the Braket SDK).

## What changed and why

| Original plan | Revised | Reason |
|---|---|---|
| LocalSimulator fallback for 28–32 qubits | Local statevector only for N ≤ 20. N = 28/32 run on **AWS Braket SV1** only; if unreachable, the UI shows the last cached SV1 result (labelled "cached") or "SV1 required". | 2^32 × 16 B = 64 GB statevector; 28q = 4 GB. Will not run on 8 GB. |
| Fixed linear-ramp angles, single shot batch | Angles **optimized classically** (CVaR-QAOA, p=2) on an exact numpy statevector for N ≤ 20, then **transferred** to 28/32 (parameter concentration). Braket executes a single sampling task per run. | Untuned p=2 QAOA on penalty-heavy QUBOs is close to random; transfer keeps SV1 to one task (~cents). |
| Approximation ratio vs. unknown optimum | Exact brute force for N ≤ 20 (vectorized); best-known (multi-restart SA) for 28/32, labelled as such. | 2^32 brute force is not tractable in Python. |
| CONAGUA `0805` = Chihuahua-Sacramento, `0807` = Cuauhtémoc | **0805 = Cuauhtémoc, 0830 = Chihuahua-Sacramento, 0831 = Meoqui-Delicias.** Use DMA-2020 layer (`Acuiferos_DMA_17092020/MapServer/0`) for recharge / committed volume / deficit, with the hydrographic-context layer as secondary. | Verified against the live SIGAGIS service. |
| CENACE SW-PML node `08CHU-115` | **SW-PEND load-zone prices** (`/SWPEND/SIM/SIN/MDA/{CHIHUAHUA|CUAUHTEMOC}/...`). Delicias/Meoqui map to zone CHIHUAHUA. | Node returns `ZERO_RESULTS`; zones return 24 hourly MXN/MWh values for today. |
| CFE Base/Intermedio/Punta TOU curve | Two pricing modes: **CENACE live wholesale PML** (default) and **CFE 9-N-style** agricultural night/day tariff (approximate, configurable constants). | Ag wells bill under tariff 9-CU/9-N, not GDMTH. |
| QAOA "beats" classical | Honest head-to-head. Framing: QAOA quality per qubit, and the 2^N simulation wall that pushes it to SV1/QPU. | SA will usually match the optimum at this size; claims must survive judge questions. |
| `neal` | Own vectorized numpy SA. | `dwave-neal` is deprecated; avoid a dependency. |
| Synchronous SV1 call from the UI | SV1 runs as a background job, polled by the page; results cached to `results/`. | 28–32q SV1 tasks take tens of seconds to minutes. |
| Soil moisture `(1 − SM)` | Normalized stress `(FC − SM)/(FC − WP)` with per-site field capacity / wilting point. | Raw volumetric SM (0.1–0.4) barely moves the reward. |

## Model

- Parcels `i` (3, 5, 7, 8) × 4 six-hour windows `t` (00–06, 06–12, 12–18, 18–24) → N = 12, 20, 28, 32 binary vars.
- Each parcel: crop (nogal, alfalfa, chile, manzana, algodón, cebolla), region, area, well flow (m³/h), pump power (kW).
- Window terms, all in MXN so weights are meaningful:
  - value_it = crop_value_i · V_i · eff_t · stress_i  (eff_t: application efficiency, lower in hot afternoon hours)
  - cost_it  = E_i · price_t  (price_t from CENACE hourly PML or 9-N tariff, averaged per window)
- QUBO:  H = Σ (cost − value)·x  + μ Σ_i (Σ_t x_it − k_i)²  + λ (Σ V_i x_it − Q_max)²
  - k_i = windows needed = round(ET0 · mult · Kc_i · area_i · 10 / V_i), clipped to 1..3
  - Q_max = cap% × Σ_i k_i V_i
- Solvers: daytime baseline, rule-based greedy, simulated annealing, QAOA (Braket LocalSimulator ≤ 20q / SV1 ≤ 34q / optional QPU ARN).

## Deliverables

- `backend/data_pipeline.py`, `backend/qubo_solver.py`, `backend/benchmarks.py`, `backend/main.py`, `frontend/index.html`
- `requirements.txt`, `README.md`, `.gitignore` (excludes the AWS key files and `.venv`)
- Verified: `python -m backend.benchmarks` and `uvicorn backend.main:app --port 8000`
