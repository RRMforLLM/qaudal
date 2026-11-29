# Qaudal — Technical Specification

| | |
|---|---|
| **Version** | Model `v6-lagunera-hydraulics` · Gemini agent (chat, voice, UI control, bill reading) · farm registry · branch `acuifero-app` |
| **Name** | Qaudal (early builds were called "Acuífero"; some infrastructure names keep it: systemd service and user `acuifero`, `/opt/acuifero`, security group `acuifero-web`, key `acuifero-key`, branch `acuifero-app`) |
| **Status** | Hackathon prototype, deployed at https://54-204-133-101.sslip.io |
| **Stack** | Python 3.12 · FastAPI · NumPy/SciPy (HiGHS) · Google Gemini API (REST, function calling, vision) · Microsoft Planetary Computer (Sentinel-2) · Amazon Braket SDK · single-file HTML/Tailwind/Chart.js/Leaflet front end · EC2 + Caddy |
| **Code size** | ~4,050 lines: 9 backend modules, 1 front-end file, 1 deploy script |

---

## 1. Purpose and scope

Qaudal tells a farm when to run its well pumps each day. It has three goals:

1. **Deliver the crop's water need**: FAO-56 crop evapotranspiration for that day and place.
2. **Stay within the CONAGUA extraction quota.** If the quota is smaller than the need, deliver the quota.
3. **Pay as little as possible for electricity.** Pumping goes into the hours with the cheapest CFE tariff or CENACE wholesale price.

It produces three outputs:
- an hourly pump schedule (or tonight's, once today's window has passed);
- a Spanish WhatsApp/SMS message for the field operator;
- a CSV log for quota-compliance records.

**Where the intelligence (SI) is.** Hackathon theme: *SI for the real world, in the field, with no hardware
of our own.*

| Layer | Module | Role |
|---|---|---|
| **AI agent** | `assistant.py` | Google Gemini with function calling. It understands the farmer by text or voice, answers only with numbers from the planner's tools, and **drives the app** (registers a farm by conversation, opens any day or what-if, switches farm or language, starts a delete). Sections 7b and 10. |
| **AI vision** | `assistant.read_bill` | Reads a photo or PDF of the farmer's CFE bill (printed tariff, period, kWh, total) to set the farm's tariff. |
| **Satellite perception** | `satellite.py` | Sentinel-2 NDVI on the parcel → canopy cover → today's crop coefficient (section 7c). |
| **Optimization** | `plan.py`, `qubo_solver.py` | Exact hourly plan for one well; QUBO/MILP with benchmarked heuristics and QAOA for several wells sharing a quota. |

The agent never invents numbers or coordinates: plan figures come from tool calls, and the parcel point comes
from the farmer's map tap or phone GPS.

The demo farm is a **real, published pecan orchard**. For farms with several wells sharing one quota, the
problem becomes combinatorial. The project formulates that case as a **QUBO** and solves it with an exact
solver, two heuristics (one of them quantum-inspired) and QAOA on Amazon Braket, with a router choosing
which result ships. **Measured result:** with real aquifer hydraulics, the exact MILP proves the optimum at
every size tested, so it is what ships. The quantum lane is kept as an honest benchmark, not as the product
(section 13).

### Out of scope (prototype)
- Actually sending WhatsApp/SMS messages. The text is generated; sending needs the WhatsApp Business API.
- Controlling pumps (SCADA/MQTT).
- Loading the farm's legal concession volume from CONAGUA's REPDA registry. Section 9 explains why.
- User accounts. Farms are added from the UI or by talking to the agent (section 7b). Each farm has an owner token
  for deletion, but there are no logins and farms can't be edited after creation.

---

## 2. Architecture

```mermaid
flowchart LR
  subgraph External sources
    OM[Open-Meteo<br/>forecast + ERA5 archive]
    CEN[CENACE SW-PEND<br/>hourly zone prices]
    CFE[CFE tariff pages<br/>9-N / 9-CU]
    CON[CONAGUA SIGAGIS<br/>aquifer balances]
    FX[Frankfurter / ECB<br/>USD→MXN]
    AWSP[AWS Price List<br/>Braket SV1]
    SG[ISRIC SoilGrids]
    OSM[OpenStreetMap Overpass]
    PC[Planetary Computer<br/>Sentinel-2 L2A]
    GEO[Open-Meteo geocoding]
    GEM[Google Gemini<br/>tools + vision]
  end
  subgraph Backend [FastAPI backend]
    DP[data_pipeline.py<br/>fetch · cache · fallback]
    FARM[farm.py<br/>profile · soil · FAO-56 Kc]
    PLAN[plan.py<br/>exact hourly plan]
    QS[qubo_solver.py<br/>QUBO · MILP · SA · SB · QAOA · router]
    BM[benchmarks.py<br/>farm & district benchmarks]
    DIS[dispatch.py<br/>WhatsApp text]
    SAT[satellite.py<br/>NDVI → Kc]
    AS[assistant.py<br/>agent · bill reader]
    API[main.py<br/>REST API]
  end
  FE[frontend/index.html<br/>Hoy · ¿Y si…? · Detalles · chat]
  BR[Amazon Braket<br/>LocalSimulator / SV1]

  OM & CEN & CFE & CON & FX & AWSP --> DP
  SG & OSM --> FARM
  DP --> PLAN & QS
  FARM --> PLAN & QS
  PLAN --> DIS
  QS <--> BR
  QS --> BM
  PC --> SAT --> PLAN
  GEO & GEM <--> AS
  PLAN --> AS
  FARM --> AS
  PLAN & QS & BM & DIS & AS --> API --> FE
  FE -- "UI state + actions" --> API
```

**Request flow for the daily plan** (`POST /api/plan`):
1. `get_live_data(day, farm_id)` gathers weather at the farm, CENACE prices, the CFE tariff, aquifer balances,
   the exchange rate and frost dates. Today's data comes from live APIs; past days from archives; up to 6 days
   ahead from the forecast.
2. `plan_block()` computes Kc (satellite when the crop is visible, else FAO-56), crop need, the quota, the
   farm's tariff (9-N, 9-CU or CENACE) and the cheapest pumping hours. The comparison timer uses the farm's own
   start hour if registered.
3. `build_block_dispatch()` writes the Spanish message for the field operator.
4. The JSON response is rendered by the front end.

---

## 3. Repository layout

```
backend/
  data_pipeline.py   external data: fetch, cache, archive replay, labeled fallbacks
  farm.py            farm profile loader, field geometry, SoilGrids soil, FAO-56 Kc, method efficiencies
  plan.py            exact hourly plan for a single block (the production plan)
  qubo_solver.py     multi-well QUBO model, Theis interference, solvers, router, QAOA/Braket
  benchmarks.py      farm-scale and district-scale benchmarks, SV1 result cache, CLI
  dispatch.py        Spanish WhatsApp/SMS message builders
  satellite.py       Sentinel-2 NDVI on the parcel → canopy cover → crop coefficient
  assistant.py       Gemini agent: grounded tools, UI-control tools, CFE bill reader, usage limits
  main.py            FastAPI app and REST endpoints
  certs/             CFE's intermediate CA certificate (CFE omits it from its TLS chain)
data/
  farm_profile.json        the active farm (Huerta Tierra Blanca), with provenance for every field
  farm_fields.json         generated: block geometry and SoilGrids soil for the active farm
  farm_profile_demo.json   previous 8-well example farm (Chihuahua, OpenStreetMap fields)
  farm_fields_demo.json    its generated fields
frontend/index.html        single-page dashboard (served by FastAPI at /)
results/
  benchmark.json           last benchmark (read by the *Detalles técnicos* tab)
  sv1_cache.json           AWS Braket SV1 results (tagged with model version)
  cache/                   runtime cache of source data (git-ignored)
  farms/<id>/              farms registered from the app (git-ignored)
deploy/redeploy.sh         pushes code + source caches to the EC2 server and restarts it
README.md · PLAN.md · TECHNICAL_SPEC.md · requirements.txt
.env                       GEMINI_API_KEY and limits (git-ignored; copied to the server with mode 600)
```

---

## 4. Data sources

### 4.1 Live and archived feeds (`backend/data_pipeline.py`)

| Feed | Endpoint | Data | Today | Past days | Cache TTL |
|---|---|---|---|---|---|
| Open-Meteo forecast | `api.open-meteo.com/v1/forecast` | hourly ET₀, soil moisture 3–9 cm, temperature, shortwave radiation at each field | live | — | 30 min |
| Open-Meteo ERA5 archive | `archive-api.open-meteo.com/v1/archive` | same variables (soil moisture 0–7 cm) for a past date; daily Tmin for frost dates | — | archive | permanent (current year's frost: 24 h) |
| CENACE SW-PEND | `ws01.cenace.gob.mx:8082/SWPEND/SIM/SIN/MDA/{zone}/{date}/{date}/JSON` | 24 hourly day-ahead prices (MXN/MWh), zones LAGUNA, CHIHUAHUA, CUAUHTEMOC, filtered by date | live | archive | 6 h / permanent |
| CFE tariff pages | `app.cfe.mx/…/AgricolaNocturna.aspx`, `AgricolaCargoUnico.aspx` | 9-N day and night, 9-CU MXN/kWh for a month/year (the ASP.NET month form is submitted) | live | archive | 24 h / permanent |
| CONAGUA SIGAGIS | `Acuiferos_DMA_17092020/MapServer/0/query` | aquifer recharge, committed volume, availability (DMA 2020) | live | live | 24 h |
| Frankfurter (ECB) | `api.frankfurter.dev/v1/{latest\|date}` | USD→MXN | live | archive | 12 h / permanent |
| AWS Price List | `pricing:GetProducts` (AmazonBraket, us-east-1) | SV1 USD/minute (needs AWS credentials) | live | live | 7 days |
| Microsoft Planetary Computer | `…/api/stac/v1/search`, `…/api/data/v1/item/statistics` | Sentinel-2 L2A scenes and mean NDVI over the parcel | latest clear scene | scene nearest the date | per request |
| Open-Meteo geocoding | `geocoding-api.open-meteo.com/v1/search` | Mexican settlement centers (GeoNames), used only to center the map | live | — | none |
| Google Gemini | `generativelanguage.googleapis.com/v1beta/models/{model}:generateContent` | the agent's replies and tool calls; CFE bill reading | live | — | none |

**Source status.** Every payload carries a `source` field, shown in the *Detalles técnicos* tab's Data sources panel:
- `live`: fetched now.
- `cache`: fetched live within the cache time limit.
- `archive`: historical record.
- `stale`: an earlier fetch reused because the source is unreachable; includes `fetched_at`.
- `fallback`: a snapshot from the code, used only when nothing is cached.

**Fallback snapshots** (`AQUIFER_FALLBACK`, `CENACE_FALLBACK`, `CFE_FALLBACK`, `FX_FALLBACK`,
`SV1_FALLBACK_USD_MIN`) are copies of real values read on 2026-11-28. They exist so the demo never hangs.
One exception: aquifer **0523** has no DMA-2020 reading yet, so it uses CONAGUA DR_0523 (2002) and is
labeled that way.

**TLS for CFE.** `app.cfe.mx` doesn't send its intermediate certificate. The pipeline verifies against
certifi's roots plus `backend/certs/entrust_ev_tls_issuing_rsa_ca2.pem`, which comes from the AIA URL in
CFE's own certificate. Verification is never turned off.

### 4.2 Published and stored sources

| Source | Used for | Where |
|---|---|---|
| Zermeño González et al. (2014), *Terra Latinoamericana* 32(1) | the farm: location, block size, trees, drip method, 5 mm/day, March–November season | `data/farm_profile.json` |
| ISRIC SoilGrids v2 (`wv0033`, `wv1500`, 0–15 cm) | field capacity and wilting point at the block | fetched by `farm --assign` → `farm_fields.json` |
| FAO-56 Tables 11–12 | crop stage lengths and Kc (initial, mid, end) for 6 crops | `farm.FAO56` |
| FAO Irrigation Water Management TM4 | application efficiency: drip 0.90, surface 0.60 | `farm.METHOD_EFFICIENCY` |
| Playán et al. (2005), *Agric. Water Manage.* 76:139–159 | sprinkler wind-drift and evaporation loss: 15.4 % by day, 8.5 % at night | `farm.METHOD_EFFICIENCY` |
| CONAGUA DR_0523 (Principal-Región Lagunera) | depth to water 140 m (Torreón–Matamoros zone, 1999) | derived pump power |
| CONAGUA DR_0523 (Principal-Región Lagunera) | transmissivity 6.9 × 10⁻⁴ m²/s and storativity 0.0111 (geometric means of the published ranges; T units inferred, see section 9) | `qubo_solver.AQUIFER_HYDRAULICS["0523"]` |
| CONAGUA DR_0831 (Meoqui-Delicias); CONAGUA 2020 via UNAM thesis | transmissivity 0.0006 m²/s, storativity 0.001 (Chihuahua wells) | `qubo_solver.AQUIFER_HYDRAULICS["0831"]` |
| Chihuahua well survey (JMAS, via IMPLAN study) | wire-to-water pump efficiency 0.60 (survey range 50–69 %) | `qubo_solver.PUMP_EFFICIENCY`, derived pump power |
| OpenStreetMap (Overpass) | field boundaries for the example 8-well farm only | `farm_fields_demo.json` |

---

## 5. Farm data model (`data/farm_profile.json`)

```jsonc
{
  "farm_name": "Huerta Tierra Blanca",
  "mode": "single_block",                 // "single_block" → plan.py; otherwise multi-well (demo farm)
  "source": "<citation>",
  "wells": [{
    "id": "TB1", "well": "Pozo Tierra Blanca", "name": "…",
    "crop": "Nogal",                       // must be a key of farm.FAO56: Nogal, Manzana, Algodón, Chile, Cebolla, Alfalfa
    "site": "mieleras",                    // must be a key of data_pipeline.SITES (gives CENACE zone, aquifer, town weather)
    "irrigation_method": "drip",           // drip | surface | sprinkler | microsprinkler
    "value_mxn_m3": null,                  // null = "always meet crop need" valuation (recommended)
    "block": {"lat": 25.4167, "lon": -103.30, "ns_m": 1120, "ew_m": 400, "provenance": "…"},
    "orchard": {"cultivars": "…", "tree_age_years": 50, "tree_height_m": 14, "spacing": "…"},
    "practice": {"mean_depth_mm_day": 5.0, "season": {"start": [3, 1], "end": [11, 30]}},
    "flow_m3h": 222.6,   "flow_provenance": "…",
    "pump_kw": 151.7,    "pump_provenance": "…",
    "aquifer": "0523"
  }]
}
```

`python -m backend.farm --assign` generates `farm_fields.json`. For a `block` entry it builds a rectangle
from the published coordinates and size, and fetches SoilGrids soil at its centre. For entries without a
`block`, it picks a real OpenStreetMap field near the site.

### 5.1 The active farm and its provenance

| Field | Value | Provenance |
|---|---|---|
| Location | 25°25′ N, 103°18′ W, 1,200 m | published; arc-minute precision, about ±1 km |
| Block | 1,120 × 400 m = 44.8 ha | published |
| Trees | Wichita, Western Schley; 50 years; 14 m; 15 m tresbolillo | published |
| Irrigation | subsurface drip, daily, mean 5 mm/day, March–November | published |
| Soil | field capacity 0.292, wilting point 0.136 m³/m³ | SoilGrids at the block |
| Well flow | 222.6 m³/h (62 L/s) | **derived**: peak-month need in 20 h. June ET₀ 8.13 mm/day (ERA5 2021–2025 at the block) × Kc 1.10 ÷ 0.90 × 44.8 ha × 10 = 4,451 m³/day ÷ 20 h |
| Pump power | 151.7 kW | **derived**: P = ρgQH/η, H = 140 m (DR_0523) + 10 m drip pressure, η = 0.60 |

---

## 6. Algorithms

### 6.1 Crop water need (`farm.kc_on`, `plan.plan_block`)

- **Crop coefficient:** FAO-56 single-coefficient curve. Kc is constant through the initial stage, rises
  linearly through development, is constant mid-season, and falls linearly through the late stage.
- **Farm season vs. crop calendar.** When the farm publishes an irrigation season, FAO's calendar sets the
  canopy curve and the farm's season sets when irrigation happens:
  - inside the farm season but before FAO's season: Kc_ini ("pre-budbreak");
  - after FAO's season: Kc_end ("post-harvest");
  - outside the farm season: Kc = 0, so no irrigation.
- **Alfalfa** (example farm) uses FAO's frost rule: its season runs from the last −4 °C day in spring to
  the first in autumn, using ERA5 daily minimum temperatures.
- **Crop need:**
  - ETc = Kc × ΣET₀(day) × `et0_mult`
  - need_m³ = ETc × area_ha × 10 ÷ η_method
  - where η_method is 0.90 for drip, 0.60 for surface, and 1 − 0.154 by day / 1 − 0.085 at night for
    sprinklers. Day vs. night is set by mean shortwave radiation above 50 W/m².

### 6.2 Single-block plan (production) (`plan.plan_block`)

```
quota_m3   = cap_pct/100 × need_m3              (cap_pct: what-if until REPDA concession is available)
deliver_m3 = min(need_m3, quota_m3, 24 h × flow)
hours      = deliver_m3 / flow                   (fractional last hour allowed)
price_h    = CFE 9-N (00–08 night rate, else day) or CENACE zone price, MXN/kWh
optimized  = fill `hours` into hours sorted by (price_h, h)          ← provably optimal for one pump
fixed      = fill the same `hours` from 08:00 onward                  ← comparison: same water, fixed timer
saving     = cost(fixed) − cost(optimized),  cost = Σ_h run_fraction_h × price_h × pump_kw
```

The response flags whether the well (`well_limited`) or the quota (`quota_limited`) is the binding limit.

### 6.3 Multi-well QUBO (`qubo_solver.build_instance`)

**Variables:** x_it ∈ {0,1}, meaning well *i* pumps during 6-hour window *t* (4 windows).
3, 5, 7 or 8 wells give 12, 20, 28 or 32 variables. District instances go up to 250 wells (1,000 variables).

```
H(x) = Σ (cost_it − value_it)·x_it                  pumping cost − value of water delivered
     + Σ_i ρ_i Σ_{t<t'} x_it x_it'                   diminishing returns: windows beyond the need k_i don't pay
     + Σ_t Σ_{i<j} κ_ijt x_it x_jt                   well interference (Theis), extra lift when neighbours pump together
     + λ (Σ V_i x_it − Q_target)²                    quota penalty; Q_target = Q_max − ½·V_min
```

The terms are built as follows:

- **Windows needed:** k_i = round(need_i / V_i), clipped to 0–4. V_i = flow × 6 h.
- **Pumping cost:** cost_it = pump_kW × 6 h × price_t.
- **Value of water when there is no crop value** (always-meet-need mode, the default):
  - value_it = B · η_it, where B = 20 × the most expensive window.
  - Delivering needed water then always outweighs its pumping cost, so solvers only choose *when* to pump.
- **Diminishing returns:** ρ_i = mean(value_i) / (k_i − ½).
- **Interference:**
  - Drawdown at well i from well j: s_ij = Q_j/(4πT) · E₁(r_ij²S/(4Tt)), with t = 6 h.
  - T and S come from the aquifer under well i (`AQUIFER_HYDRAULICS`, keyed by CONAGUA code).
  - The extra energy fraction s_ij/H_i, times well i's pumping cost, gives κ.
  - With the published values, wells 500 m apart get < 10⁻⁴ m (Lagunera, 0523) or about 0.01 m
    (Meoqui-Delicias, 0831) of extra drawdown over 6 h, so this term is effectively zero.
- **Quota penalty weight:** λ = 2·max|net| / V_min².

**Business objective (evaluation):** the first three terms with the signs flipped. The quota is checked
exactly, not through the penalty.

### 6.4 Engines

| Engine | Function | Method |
|---|---|---|
| Exact | `solve_exact` | HiGHS MILP via `scipy.optimize.milp`. Quadratic terms are linearized exactly (y ≥ x_a + x_b − 1, valid because all quadratic coefficients are ≥ 0). Returns the best plan found and a proven bound. |
| Simulated annealing | `solve_sa` | Vectorized Metropolis: 64 replicas, 1,500 sweeps, geometric temperature schedule. |
| Simulated bifurcation (quantum-inspired) | `solve_sb` | Goto et al. 2021. Half the replicas ballistic (bSB), half discrete (dSB); 2,000 steps, dt = 0.25; linear fields via an auxiliary spin. |
| QAOA | `run_qaoa` | p = 2. Angles trained classically on an exact NumPy statevector of the 12-qubit instance (CVaR α = 0.2, COBYLA) and reused at larger sizes. One 1,000-shot Braket task: LocalSimulator up to 20 qubits, SV1 up to 34, optional QPU via `BRAKET_QPU_ARN`. |
| Greedy (rule-based) | `solve_greedy` | Biggest need first, cheapest windows, stop at the quota. |
| Baseline | `solve_baseline` | Fixed daytime timer, ignores the quota. |
| Feasibility layer | `repair` | Applied to every heuristic: drop windows that lose money, trim to the quota by lowest value per m³, fill leftover quota. The best of the 8 lowest-energy replicas is kept. |
| Router | `solve_auto` | The exact solver gets 2 s. If it proves the optimum, that plan ships. Otherwise the best of SB, SA (≤ 200 variables) and the exact solver's partial result ships. |

### 6.5 Benchmarks (`benchmarks.py`)

- **Farm scale:** 12, 20, 28, 32 variables. All engines run on each instance, and the ratio is net value
  divided by the exact solver's proven optimum or bound.
- **District scale:** 25, 100 and 250 synthetic wells on a 500 m grid, run on archived data for
  2025-07-15 with a 60 % quota. The exact solver runs twice, with the router's 2 s budget and with 10 s
  for reference. SB, SA and greedy run once each.
- **Quantum lane:** circuit depth, two-qubit gate count and statevector memory per size.
- **Output:** `results/benchmark.json`, which the *Detalles técnicos* tab reads.

---

## 7. REST API (`backend/main.py`)

| Method | Path | Body / query | Returns |
|---|---|---|---|
| GET | `/` | — | the dashboard |
| GET | `/api/config` | — | `{allow_billed, assistant, max_future_days}` |
| GET | `/api/farms` | — | registered farms |
| POST | `/api/farms` | farm spec (section 7b) | the new farm and a one-time `owner_token` |
| DELETE | `/api/farms/{id}` | header `X-Owner-Token` | `{deleted}`; 403 without the right token |
| GET | `/api/live-data` | `?date=YYYY-MM-DD&farm_id=` (optional) | all source data for the date, with status per feed |
| POST | `/api/plan` | `{farm_id?, date?, cap_pct=100, et0_mult=1.0, pricing?: "cfe9n"\|"cfe9cu"\|"cenace", baseline_start_h?}` | single-block plan: agronomy, hourly optimized and fixed schedules, savings, quota/well flags, tariff and baseline origin, dispatch text |
| POST | `/api/chat` | `{farm_id?, lang, messages, ui?}` | `{reply, tools, actions, model}` (section 7b) |
| POST | `/api/bill` | raw image/PDF body | tariff, period, kWh, total read from a CFE bill (section 7b) |
| POST | `/api/optimize` | `{n_qubits: 12\|20\|28\|32, date?, cap_pct, et0_mult, pricing, backend: "off"\|"local"\|"sv1"}` | multi-well comparison of all engines, router decision, QAOA info. A `sv1` request returns a `job_id`. |
| GET | `/api/jobs/{id}` | — | status and result of an SV1 job |
| GET | `/api/benchmark` | `?refresh=true` (only with billing allowed) | `results/benchmark.json` |

Dates can be any past day or up to 6 days ahead (forecast). Validation is done by Pydantic: `cap_pct` 20–120,
`et0_mult` 0.5–3.0, `baseline_start_h` 0–23. `/api/optimize` and `/api/benchmark` take the same `farm_id`.

---

## 7b. Farm registry and assistant

**Farm registry (`backend/farm.py`):**
- `GET /api/farms` lists farms.
- `POST /api/farms` registers one. Required: `name`, `location_label`, `lat`, `lon`, `crop`,
  `irrigation_method`, `area_ha`. Optional: `flow_ls`, `pump_hp`, `depth_m`, `cenace_zone`, `aquifer`,
  `cfe_tariff` (`9N`/`9CU`), `current_start_h` (0–23). The response includes a one-time `owner_token`;
  only its SHA-256 is stored.
- `DELETE /api/farms/{id}` with header `X-Owner-Token` deletes a user-created farm (403 otherwise).
- Plan pricing resolves as: request `pricing` → the farm's `cfe_tariff` → 9-N (`context.tariff_source`
  = `scenario` / `farm` / `assumed`). 9-CU is flat, so `cheap_hours = []` and savings are 0 by construction.
- The comparison timer resolves as: request `baseline_start_h` → the farm's `current_start_h` → 08:00
  (`context.baseline_source` = `scenario` / `farm` / `convention`). The UI states any assumption.
- The *Hoy* view switches to the next day's forecast plan once the current hour (America/Chihuahua) is
  past both the last pumping hour and the end of the cheap window.
- Missing well data is derived and labeled:
  - flow = peak-month ET₀ (ERA5, last 5 complete years at the point) × FAO-56 Kc mid ÷ method efficiency × area, delivered in 20 h;
  - power = ρgQ(depth + method pressure)/0.60.
- Soil comes from SoilGrids at the point. Farms are stored in `results/farms/<id>/` and are live immediately.
- Every plan, live-data and optimize call takes `farm_id`. The farm's own coordinates drive weather, soil
  and frost; its CENACE zone (validated against CENACE on creation) and aquifer are optional.
- Without a zone, plans use the national CFE 9-N tariff.
- Limits: 5 new farms per hour per client address and 300 farms per deployment; locations must be in Mexico.

**Assistant (`backend/assistant.py`, `POST /api/chat`):** Google Gemini `generateContent` with function calling.

| Tool | Returns |
|---|---|
| `get_plan(date, water_pct, heat_pct, pricing)` | the same plan as the dashboard, summarized: on/off times, hours, water, need, quota and well flags, savings, cheap hours, prices, dispatch text |
| `get_farm()` | farm facts and the provenance of each value |
| `get_data_sources(date)` | the status and fetch time of each source |

**Agent tools (UI control).** `POST /api/chat` also takes `ui`: `{screen, farm_form_open, picked: [lat, lon] | null, picked_by: "map" | "gps"}`. It returns `actions`, which the page executes in order.

| Tool | Action / effect |
|---|---|
| `show_screen(screen)` | `screen`: switch tab (hoy / whatif / tech) |
| `show_scenario(date, water_pct, heat_pct)` | `scenario`: sets and runs the ¿Y si…? controls; returns the same summary as `get_plan` |
| `list_farms()` / `switch_farm(farm_id)` | `farm`: select a registered farm (later tool calls in the same turn use it) |
| `set_language(lang)` | `lang` |
| `find_place(query)` | server only: Open-Meteo geocoding, Mexico, settlement centers |
| `fill_farm_form(fields…, center_lat/lon, use_gps)` | `form`: open and fill the add-farm form, center the map, or ask the browser for GPS |
| `register_farm(fields…)` | `create_farm` with `ui.picked` as the point (error if none); `farm_created` carries the owner token to the browser only; shares the 5/hour creation limit |
| `delete_farm()` | `delete`: the page's own owner-token delete, with a confirm dialog |

The model never supplies the parcel coordinates. Tool rounds per message: 6.

**Bill reader (`POST /api/bill`, `assistant.read_bill`).** Raw body is a JPG, PNG, WebP, HEIC or PDF (≤ 6 MB). Gemini
reads it with a JSON response schema: is it a CFE bill, the printed tariff, period, kWh and total. 9-N and 9-CU map
to `cfe_tariff`; other tariffs are reported but not modeled. Nothing is stored, personal fields aren't requested,
and calls share the assistant's rate limits.

- **Dates:** any past day (archive) up to 6 days ahead (forecast).
- **Grounding:** the system prompt forbids numbers not returned by a tool and asks for WhatsApp-length
  answers, with times in plain Spanish.
- **Model:** `GEMINI_MODEL`, or the newest stable `gemini-*-flash` model listed for the key. The model turn
  is echoed back verbatim, so thought signatures are preserved.
- **Limits:** 20 messages per hour per client address, 400 per day per deployment, 600 characters per
  message, the last 12 turns.

## 7c. Satellite crop coefficient (`backend/satellite.py`)

| Step | Method | Source |
|---|---|---|
| Scene | newest Sentinel-2 L2A scene ≤ 20 days before the plan date, scene cloud < 20 % | Microsoft Planetary Computer STAC (`/api/stac/v1/search`) |
| NDVI | mean of (B08 − B04)/(B08 + B04) over the field polygon; the +1000 offset removed for processing baseline ≥ 04.00 | Planetary Computer statistics (`/api/data/v1/item/statistics`) |
| Canopy cover | fc = (NDVI − 0.15)/(0.85 − 0.15), clipped to 0–1 | Gutman & Ignatov (1998) |
| Kc | Kd = min(1, 2·fc, fc^(1/(1+h))); Kc = 0.15 + Kd·(Kc_mid − 0.15) | Allen & Pereira (2009); h and Kc_mid from FAO-56 Table 12 |

- **When it is used:** inside the farm's season (if it publishes one), when fc ≥ 0.10. If FAO's calendar
  says dormant but the canopy is green, the stage is "active canopy" and the satellite Kc is used.
- **When it isn't:** if fc < 0.10 while FAO expects a crop, the plan keeps FAO-56 and reports
  `satellite_note = "no_crop_visible"`.
- **Caching:** per field and date (permanent for past dates, 6 h for today).
- **Limits:** scene-level cloud filter only (no per-pixel mask); NDVI also counts cover crops and weeds under
  trees; the NDVI endpoints 0.15/0.85 are typical values, not calibrated per site.

## 8. Testing with other data

### 8.1 Without code changes
- **Any past date:** use the *¿Y si…?* tab, or `POST /api/plan {"date": "2024-06-20"}`. Weather, CENACE
  prices, the CFE tariff and the exchange rate are fetched from their archives for that date.
- **What-if scenarios:** quota % (`cap_pct`), heat multiplier on the real ET₀ (`et0_mult`), and price
  source (`pricing`).
- **Benchmark on another day or scenario:**
  `python -m backend.benchmarks --date 2024-06-20 --cap 50 --pricing cenace`.

### 8.2 A different farm
**From the app (no code, no restart):** *+ Agregar huerta*, or tell the agent "quiero registrar mi huerta".
Section 7b lists the fields; everything else is derived or fetched for the point.

**As the built-in demo farm (files):**
1. Edit `data/farm_profile.json`, keeping the schema in section 5:
   - `block` coordinates and size;
   - `crop`, which must be one of the six FAO56 keys;
   - `irrigation_method`, `flow_m3h`, `pump_kw`;
   - `practice.season`, optional.
2. `site` must exist in `data_pipeline.SITES`. Current sites: `delicias`, `meoqui`, `cuauhtemoc`, `mieleras`.
   For a new region, add an entry with the town's coordinates, its CENACE load zone (check it returns
   data at `…/SWPEND/SIM/SIN/MDA/{ZONE}/…`) and its CONAGUA aquifer code.
3. Run `python -m backend.farm --assign` (fetches SoilGrids soil, or an OpenStreetMap field).
4. Restart the server; to update the deployed copy, run `./deploy/redeploy.sh`.

To switch back to the multi-well example farm, copy `farm_profile_demo.json` and `farm_fields_demo.json`
over the active files.

### 8.3 Current limits on "other data"
- **Crops:** only the six crops in `FAO56`. Adding a crop means adding its FAO-56 Table 11/12 row.
- **Regions:** farms registered from the app use their own coordinates for weather, soil and satellite. The
  CENACE zone and aquifer code are optional (validated); without a zone, the CFE tariff is used. The built-in
  demo farm's zone and aquifer come from the `SITES` table. The time zone is fixed at UTC−6 (correct for
  Chihuahua and Coahuila).
- **Farms are added from the UI** (section 7b); the production plan supports one block per farm. The screens adapt to whatever
  farm the profile describes (section 10).
- **Engine time resolution:** 6-hour windows. The single-block plan is hourly.

---

## 9. What is still not from a data source

| Item | Value | Status |
|---|---|---|
| Water quota | `cap_pct` × crop need | **What-if input.** The real concession volume is in CONAGUA's REPDA, whose server blocks automated requests (HTTP 403 bot protection). |
| Well flow, pump power | 222.6 m³/h, 151.7 kW | **Derived** from published data (section 5.1), using two unsourced engineering conventions: a **20 h design pumping time** and **10 m drip operating pressure**. Replace with a pump test. |
| Fixed-timer comparison start | the farm's `current_start_h`, else 08:00 | Grower input when registered; otherwise a labeled convention (the start of the 9-N day period). Tierra Blanca's real timer isn't published. |
| CFE tariff | the farm's `cfe_tariff`, else 9-N | Grower input when registered; otherwise labeled "assumed" in the plan. |
| Day/night radiation threshold | 50 W/m² | Modeling choice. |
| Always-meet-need weight | B = 20 × the most expensive window | Modeling choice that makes delivering the need dominate. It doesn't affect which hours are chosen. |
| District wells | 500 m grid, specs ±20 % around the real block | Synthetic, by design. |
| Lagunera transmissivity units | T = 6.9 × 10⁻⁴ m²/s | **Inferred.** DR_0523 prints the range 0.079–6.04 × 10⁻³ as "m²/día". Its hydraulic conductivity (0.28–6.37 × 10⁻⁵ m/s) over ~100 m of saturated alluvium implies T of order 10⁻³ m²/s, so the value is read as m²/s (likely a unit typo in the report). Read as m²/day, interference would be even more negligible. |
| Solver settings | SA sweeps and replicas, SB steps and dt, router budget 2 s, QAOA p = 2, CVaR α = 0.2 | Algorithm settings, tuned once. |
| Month length, SaaS price | 30 days; 120 MXN/ha/month | Business display only (the SaaS price isn't shown in the current UI). |
| Fallback snapshots | section 4.1 | Real values from 2026-11-28, used only when a source is down; always labeled. |

---

## 10. Front end (`frontend/index.html`)

Single file, no build step. Uses Tailwind (CDN), Chart.js 4.4, Leaflet 1.9 with Esri World Imagery tiles,
and the Inter font. It is built farmer-first: **Spanish by default, with an English toggle that switches
every screen**, plain language, and a layout that works on a phone.

**What lives in the front end:** only the interface text in both languages, plus the crop names used in
sentences ("tus nogales", "tu alfalfa"). **Everything about the farm comes from `POST /api/plan`:**

| Shown on screen | Comes from |
|---|---|
| Farm name, location, source citation | `context.farm_name`, `context.location_label`, `context.source_short` (from `farm_profile.json`) |
| Crop ("tus nogales", "30 ha de manzano") | `context.crop` |
| Coordinates, elevation, uncertainty circle | `farm.block` (`lat`, `lon`, `elev_m`, `uncertainty_m`) |
| Cheap-power hours (shading, "de las 12 de la noche a las 8 de la mañana") | `context.cheap_hours` (9-N night hours from the tariff; for CENACE, the 8 cheapest hours) |
| Prices in the explanation | `context.price_low_mxn_kwh`, `context.price_high_mxn_kwh` (live CFE tariff) |
| Comparison timer ("desde las 8 de la mañana") | `scenario.fixed_timer_start_h` |
| Price zone, aquifer code and name | `context.cenace_zone`, `context.aquifer_code`, `context.aquifer_name` |
| Irrigation method, season, well provenance (ES/EN) | `farm.irrigation_method`, `farm.practice.season`, `farm.*_provenance(_es)` |
| What-if example days | last complete season (current year − 1), so the archive has every day |

This was checked by swapping in a test farm (Cuauhtémoc, apple, micro-sprinkler, 30 ha). Every screen
changed with no front-end edits.

- **Hoy / Today** (for the grower):
  - Once today's pumping and cheap window are over (America/Chihuahua time), it shows tonight's plan
    (tomorrow's date, from the forecast).
  - The instruction itself, in large type: *"Prende la bomba a las 12 de la noche · Apágala a las 4:55 de
    la madrugada"*. Times are said the way people say them. It reads "Hoy no riegues" outside the season
    and "Deja la bomba prendida todo el día" when the well can't keep up.
  - A 24-hour bar: cheap-power hours shaded, pumping in green.
  - **Send by WhatsApp:** a `wa.me` link with the Spanish message ready for the field operator.
  - Three plain questions: *¿Cuánta agua?*, *¿Cuánto me ahorro?*, *¿Me paso de mi cuota?*. The quota is
    labeled as an example until REPDA is loaded.
  - *¿Por qué este plan?*: up to five sentences in everyday words, including any assumption (tariff not
    registered, start hour not registered) and the flat-tariff case (9-CU: "$0 by moving hours").
  - **🧠 Cómo lo decidió Qaudal:** the inputs behind the plan (weather type, satellite scene date or FAO-56,
    prices, exact optimizer) and a *Háblale a Qaudal* button.
  - The orchard on satellite imagery.
- **¿Y si…? / What if…?:** pick a day, cut the water allowance (40–100 %) or add heat (+0–60 %), and see
  the same plain view.
- **Detalles técnicos / Technical details:**
  - optimized vs. fixed-timer hours;
  - ET₀, Kc, ETc and costs;
  - farm provenance, including how the well was derived;
  - data-source status;
  - the multi-well engine table, the charts, and the QAOA button;
  - the CONAGUA CSV log (column names follow the selected language);
  - next to the QAOA lane, the measured result: the exact optimizer wins at every size tested.
- **Farm selector and *+ Agregar huerta*:** a form with a map to tap the parcel, crop, method, hectares,
  optional well data, CFE tariff (or *📷 Leer de mi recibo de luz*) and pumping start hour. The owner token is
  kept in `localStorage` (`qaudal.owners`); *Borrar esta huerta* appears only for the owner.
- **Asistente (💬):** chat panel above everything else, with suggested questions, 🎤 voice input (the browser's
  speech recognition, es-MX; hidden where unsupported) and 📷 bill upload. Each message sends the screen state;
  the reply's `actions` are performed in order (`screen`, `scenario`, `farm`, `lang`, `form` with GPS,
  `farm_created`, `delete`).

## 11. Deployment

| Item | Value |
|---|---|
| Host | EC2 t3.small, Amazon Linux 2023, us-east-1, `i-05800b36926f7aa9c` |
| Address | Elastic IP 54.204.133.101 → https://54-204-133-101.sslip.io (Caddy, automatic Let's Encrypt certificate) |
| Processes | systemd `acuifero` (uvicorn on 127.0.0.1:8000, user `acuifero`) + systemd `caddy` (ports 80/443) |
| Python | uv-managed 3.12 virtualenv in `/opt/acuifero/.venv` |
| Network | Security group `acuifero-web`: 80/443 public, 22 from the owner's IP only |
| Credentials | **None on the server.** The `claude` IAM user can't create roles, and billed actions are disabled (`QAUDAL_ALLOW_BILLED=0`). |
| Blocked sources | CFE and CONAGUA return HTTP 403 to AWS addresses. `redeploy.sh` ships the last values fetched from a normal connection; they show as `cache` for 24 h, then `stale`. |
| Update | `./deploy/redeploy.sh` (tar → scp → install requirements → restart) |
| Cost | about $19.5/month (instance $15.2, IPv4 $3.65, 12 GB gp3 $0.96) |
| Teardown | commands in README → "Public deployment" |

### Configuration
| Variable | Default | Effect |
|---|---|---|
| `QAUDAL_ALLOW_BILLED` (or legacy `ACUIFERO_ALLOW_BILLED`) | `0` | `1` enables SV1/QPU runs and benchmark refresh through the API |
| `AWS_PROFILE` | — | AWS credentials for SV1 and the Price List API (local use) |
| `BRAKET_QPU_ARN` | Rigetti Cepheus-1-36Q (us-west-1) | target for `--qpu` |

---

## 12. Running locally

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/uvicorn backend.main:app --port 8000          # http://localhost:8000
.venv/bin/python -m backend.data_pipeline 2025-07-15    # print all source data for a date
.venv/bin/python -m backend.farm --assign               # (re)build field geometry + soil for the profile
.venv/bin/python -m backend.benchmarks                  # farm + district benchmark → results/benchmark.json
AWS_PROFILE=claude .venv/bin/python -m backend.benchmarks --sv1   # also QAOA on SV1 (billed, ≈ $1)
```

Pinned at build time: Python 3.12.12, fastapi 0.165.0, uvicorn 0.55.0, pydantic 2.14.4, requests 2.34.2,
numpy 2.5.5, scipy 1.18.1, amazon-braket-sdk 1.128.2, boto3 1.44.13, certifi 2026.11.20.

---

## 13. Current results

### Real block (CFE 9-N; same water as a fixed 08:00 timer)

| Day | FAO-56 stage | Crop need | Pumping | Saving |
|---|---|---|---|---|
| 28 Nov 2026 (live) | post-harvest | ≈ 1,060 m³ | 4.8 h, all at night | $274 (50 %) |
| 15 Apr 2025 | initial | 2,001 m³ | 9.0 h | $449 (44 %) |
| 15 Jul 2025 | mid-season | 2,968 m³ | 13.3 h | $449 (30 %) |
| 15 Jul 2025, 70 % quota | mid-season | 2,968 m³ (2,077 allowed) | 9.3 h | $449 (43 %) |

The saving tops out at about $449/day: 8 night hours × $0.37/kWh price difference × 151.7 kW.

### Multi-well benchmark (2025-07-15, 60 % quota)

- **Exact MILP:** proves the optimum at every size, up to 250 wells in 0.9 s.
- **8-well instance on the *Detalles técnicos* tab** (28 Nov 2026, full quota): SB costs 7.3 % more and SA 9.1 % more
  than the optimum for the same water. Rule-based greedy happened to be optimal.
- **Benchmark (60 % quota):**
  - QAOA reaches 1.000 of the optimum at 12 qubits and 0.994–0.996 at 20 (it varies slightly between runs).
  - Rule-based greedy reaches 0.68–0.78 on the net-value ratio.
- **Where the quantum-inspired solver can win:** in an earlier, tighter configuration (smaller wells, so
  more windows needed), the MILP couldn't finish in 2 s at 250 wells and the router shipped SB. Whether
  quantum-inspired solvers win depends on instance size and how tight the quota is.

### AWS Braket
- SV1 cost, measured: 28 qubits 35 s ($0.044); 32 qubits 822 s ($1.03).
- Those runs used model v1 and are marked stale. Rerunning with `--sv1` costs about $1.07.

---

## 14. Known limitations and next steps

1. **REPDA:** load concession volumes and wellhead positions once CONAGUA allows automated access, or from
   an official bulk download.
2. **Real pump data:** replace the derived flow and power with the farm's pump test, which removes the 20 h
   and 10 m conventions.
3. **Aquifer hydraulics:** confirm DR_0523's transmissivity units with CONAGUA or a pumping-test study.
4. **Farms:** editing a registered farm (including updating the tariff from a later bill), user accounts, and
   several blocks per farm with sector valves.
5. **Engine time resolution:** hourly windows for multi-well instances (24 variables per well).
6. **Delivery:** WhatsApp Business API sending; webhook/MQTT output for pump controllers.
7. **Agent:** WhatsApp as the channel (the same tools behind the WhatsApp Business API), and a stricter "is this a
   CFE bill?" check (a clearly labeled test image was accepted).
8. **Blocked sources from the cloud:** a scheduled job, run from a non-datacentre network, that refreshes
   the CFE and CONAGUA caches.

---

## 15. References

- Zermeño González A. et al. (2014). Efecto del sistema de riego y clima en la eficiencia del uso de agua de nogal pecanero. *Terra Latinoamericana* 32(1). https://scielo.org.mx/scielo.php?pid=S0187-57792014000100023&script=sci_arttext
- Allen R.G. et al. (1998). *Crop evapotranspiration*, FAO Irrigation and Drainage Paper 56. https://www.fao.org/4/x0490e/x0490e0b.htm
- Playán E. et al. (2005). Day and night wind drift and evaporation losses in sprinkler solid-sets and moving laterals. *Agric. Water Manage.* 76:139–159.
- CONAGUA. Determinación de la disponibilidad de agua, acuífero Principal-Región Lagunera (DR_0523). https://www.gob.mx/cms/uploads/attachment/file/102876/DR_0523.pdf
- CONAGUA. Determinación de la disponibilidad de agua, acuífero Meoqui-Delicias (DR_0831). https://www.gob.mx/cms/uploads/attachment/file/103592/DR_0831.pdf
- CFE. Tarifa 9-N and 9-CU. https://app.cfe.mx/Aplicaciones/CCFE/Tarifas/TarifasCRENegocio/Tarifas/AgricolaNocturna.aspx
- Goto H. et al. (2021). High-performance combinatorial optimization based on classical mechanics. *Science Advances* 7:eabe7953.
- Theis C.V. (1935). The relation between the lowering of the piezometric surface and the rate and duration of discharge of a well using groundwater storage. *Trans. AGU* 16:519–524.
