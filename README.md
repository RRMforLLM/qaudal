# Chihuahua Irrigation & Aquifer Quota Optimizer — solver-agnostic QUBO engine

Schedules well pumps across farm parcels in the Delicias / Meoqui / Cuauhtémoc corridors so that
crop water value minus pumping cost is maximized **without exceeding a CONAGUA extraction cap**.

The problem is written once, as a QUBO, and solved by several kinds of engine. An automatic router
picks which one ships:

| Engine | Kind | Role |
|---|---|---|
| Exact MILP (HiGHS) | classical, exact | Proves the optimum when it finishes; the router tries it first with a 2 s budget |
| Simulated bifurcation | quantum-inspired (the algorithm behind Toshiba SQBM+) | Takes over when the MILP can't finish in the time budget |
| Simulated annealing | classical heuristic | Second heuristic for comparison |
| QAOA p=2 on Amazon Braket | quantum, as a "quantum lane" | Run alongside as a benchmark; the router never waits on it |
| Greedy, daytime baseline | rule-based | What farm software and current practice do |

## Interface

- **Today's plan** (farm owner or irrigation manager):
  - savings against a fixed daytime timer;
  - how much of the CONAGUA quota the plan uses;
  - the pump schedule for each well;
  - a map of the wells;
  - the Spanish WhatsApp message for the field operator;
  - a CSV compliance log for CONAGUA reporting.
- **Simulate:** set the water quota, a heatwave, the tariff and the number of wells, then compare the plan with the fixed timer.
- **Engine** (for technical judges): which solver the router chose and why, every solver's results, the scaling charts, and the QAOA quantum lane.

The dispatch message is built in `backend/dispatch.py`. Actually sending it needs the WhatsApp
Business API or an SMS gateway, which the demo doesn't connect. Well locations on the map are
illustrative.

## Run it (≈ 60 s)

Requires [uv](https://docs.astral.sh/uv/) (or any Python 3.10–3.13; the Braket SDK does not support 3.14 yet).

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -r requirements.txt
.venv/bin/uvicorn backend.main:app --port 8000      # open http://localhost:8000
```

Benchmark (about 60 s; writes `results/benchmark.json`, which the dashboard's scaling charts read):

```bash
.venv/bin/python -m backend.benchmarks                       # farm scale + district scale
.venv/bin/python -m backend.benchmarks --no-district         # farm scale only (~10 s)
.venv/bin/python -m backend.benchmarks --cap 50 --et0 2.0 --pricing cfe9n
```

## Public deployment (AWS)

Live at **https://54-204-133-101.sslip.io**. It's an EC2 t3.small in us-east-1: Amazon Linux 2023,
uvicorn behind Caddy (automatic HTTPS via sslip.io), Elastic IP 54.204.133.101. It costs about $19.5 a
month (instance ~$15.2, public IPv4 ~$3.65, 12 GB gp3 ~$0.96).

- **Redeploy after changes:** `./deploy/redeploy.sh`. This needs `~/.ssh/acuifero-key.pem`, and SSH only
  accepts the IP it was deployed from; update security group `acuifero-web` if yours changes.
- **No AWS credentials on the server.** Billed actions (Braket SV1/QPU, benchmark re-runs) are off
  (`ACUIFERO_ALLOW_BILLED=0`), and the SV1 price uses its labeled fallback.
- **CFE and CONAGUA block AWS addresses** (HTTP 403 bot protection). The redeploy script ships the last
  values fetched from a normal connection. They show as "cached" for 24 h, then "stale" with the fetch
  time. CENACE, Open-Meteo and Frankfurter work live from AWS.
- **Tear down:**
  ```bash
  aws ec2 terminate-instances --instance-ids i-05800b36926f7aa9c --profile claude
  aws ec2 release-address --allocation-id eipalloc-0f6eb26847aa81671 --profile claude   # after the instance stops
  aws ec2 delete-security-group --group-name acuifero-web --profile claude
  aws ec2 delete-key-pair --key-name acuifero-key --profile claude
  aws s3 rb s3://acuifero-deploy-566057504185-probe --force --profile claude
  ```

## AWS Braket (optional; quantum lane at 28–32 qubits)

A 28-qubit statevector needs 4 GiB and a 32-qubit one 64 GiB, so those sizes run on Braket SV1.

```bash
aws configure --profile claude    # access key, secret, region us-east-1
AWS_PROFILE=claude .venv/bin/python -m backend.benchmarks --sv1      # billed, ≈ $1.07 (measured)
AWS_PROFILE=claude .venv/bin/uvicorn backend.main:app --port 8000
```

SV1 results are cached in `results/sv1_cache.json`, tagged with the formulation version. A cached
run from an older formulation is reported as stale, not shown. Measured on 2026-11-28: 28 qubits ran
for 35 s ($0.044) and 32 qubits for 822 s ($1.03). Never keep access keys in this folder; `.gitignore`
excludes them.

## Data sources

Any plan date works: **today uses live feeds; past days replay archived real data** (Simulate tab, or
`python -m backend.benchmarks --date 2025-07-15`).

| Source | Used for | Today | Past days |
|---|---|---|---|
| Open-Meteo forecast / ERA5 archive | hourly ET₀, soil moisture, temperature, solar radiation at each field | live | archive |
| Open-Meteo ERA5 archive (daily Tmin) | last/first −4 °C frost dates (alfalfa season, FAO-56) | live | archive |
| CONAGUA SIGAGIS `Acuiferos_DMA_17092020` | aquifer recharge, committed volume, availability | live | live |
| CENACE SW-PEND | hourly day-ahead price, zones CHIHUAHUA / CUAUHTEMOC | live | archive |
| CFE tariff pages (9-N, 9-CU) | MXN/kWh for that month; night = 00:00–08:00 | live | archive (that month/year) |
| Frankfurter (ECB) | USD → MXN | live | archive |
| AWS Price List API | SV1 USD/min | live | live |

Published sources:

| Source | Used for |
|---|---|
| OpenStreetMap (Overpass) | real field and orchard boundaries; hectares; well marker at field centroid |
| ISRIC SoilGrids v2 | field capacity and wilting point at each field |
| FAO-56 Tables 11–12 | seasonal crop coefficient for the plan date (out of season → no irrigation demand) |
| FAO Irrigation Water Management TM4; Playán et al. 2005 | water reaching the crop: drip 90 %, surface 60 %; sprinkler/micro-sprinkler 84.6 % by day vs 91.5 % at night (day/night from live solar radiation) |
| CONAGUA DR_0831 (Meoqui-Delicias); CONAGUA 2020 via UNAM thesis | transmissivity 0.0006 m²/s and storativity 0.001 for Theis well interference |
| JMAS Chihuahua well survey | 60 % wire-to-water pump efficiency (survey range 50–69 %) |

Still not from a source, and labeled in the app:
- **Grower inputs** (`data/farm_profile.json`): pump kW, well flow, irrigation method and crop value per m³. The demo farm's values are examples.
- **Water quota:** a % slider until the legal concession volume is loaded from CONAGUA REPDA. That server was blocking automated requests during the build.
- **Synthetic:** the district-scale wells.
- **Business assumption:** the SaaS price.

## Model

x[i,t] = 1 means parcel i's well runs during six-hour window t (4 windows; 3/5/7/8 parcels → 12/20/28/32 variables).

```
H(x) = Σ (cost_it − value_it)·x_it                pumping MXN − crop value of the water (efficiency drops in the hot afternoon)
     + Σ_i ρ_i Σ_{t<t'} x_it·x_it'                 diminishing yield response; windows past the crop's need stop paying
     + Σ_t Σ_{i<j same field} κ_ijt x_it·x_jt      well interference: simultaneous pumping deepens the shared drawdown cone
     + λ (Σ V_i·x_it − Q_target)²                  CONAGUA cap; target sits ½ window below Q_max so the minimum stays feasible
```

The first three terms are exactly the business objective. Only the cap is a penalty, so after each
engine runs, a classical feasibility step trims or fills the schedule to respect the cap. Interference
couples the parcels, so the problem no longer splits parcel by parcel. The MILP linearizes the
quadratic terms exactly, and its proven bound is the reference for every approximation ratio.

## Results (15 Jul 2025, archived real data, CFE 9-N July 2025, quota 60 %)

- **Farm scale (12–32 variables):** the MILP proves the optimum in ≤ 0.03 s. Simulated bifurcation and
  annealing also reach it after the feasibility step. QAOA reaches it at 12 and 20 qubits. Rule-based
  greedy reaches 0.75–0.89, and the fixed daytime timer uses 167 % of the quota.
- **Well interference is negligible.** Computed from the aquifer's published transmissivity, a neighbour
  at 500 m adds about 0.01 m of drawdown over a 6-hour window, against about 120 m of pumping lift.
  An earlier version assumed a 25 % interference cost. That assumption was wrong, and it was the only
  thing that made the district instances hard.
- **District scale (25–250 synthetic wells, up to 1,000 variables):** with real interference the MILP
  proves the optimum in ≤ 0.3 s at every size. Simulated bifurcation reaches 0.97–0.998 and annealing
  0.95–0.97. The router always ships the exact solution. The quantum-inspired and QAOA engines are
  benchmarks on the same QUBO, not what produces today's plan.
- **Caveat on savings:** the optimizer may leave crop need partly unmet when pumping isn't worth its
  cost at the grower's crop value per m³ (an example value in the demo profile). Compare "crop need
  met" alongside "saved" before quoting a saving.
