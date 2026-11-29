# Qaudal — pump planning for pecan orchards on overexploited aquifers

> **SI for the real world: the field.** Every night in the Comarca Lagunera a grower decides when to turn
> on a well pump on an overexploited aquifer. Qaudal makes that decision from data the farm doesn't have to
> collect (no hardware): weather for that exact field, a satellite reading of the canopy, the day's CFE/CENACE
> power prices and the aquifer. It hands back one instruction a grower or field operator can follow
> (*"prende la bomba a las 12 de la noche, apágala a las 4:55"*) and can share on WhatsApp.
> **Live:** https://54-204-133-101.sslip.io

**Where the intelligence is:**

| Layer | What it does | Real or assumed |
|---|---|---|
| **AI agent (Google Gemini, tool calling)** | Understands the farmer by text or voice (es-MX); answers only with numbers from the planner; **drives the app** (registers a farm by conversation, opens any day or what-if, switches farm or language). | Every number comes from a tool call. The parcel point comes from the farmer's map tap or GPS, never from the model. |
| **AI vision on the CFE bill (Gemini)** | The farmer photographs the electricity bill (📷 in the chat or on the form); the model reads the printed tariff, period, kWh and total, and fills the tariff, replacing the "assumed 9-N". | Read from the farmer's own bill; shown back for checking. The image isn't stored; name, address and service number are not extracted. |
| **Satellite perception (Sentinel-2 L2A)** | Measures canopy greenness (NDVI) on the parcel and turns it into today's crop water coefficient (Allen & Pereira 2009). | Live from Microsoft Planetary Computer. If no crop is visible, the plan falls back to FAO-56 and says so. |
| **Optimization** | Chooses the pumping hours that meet the crop need inside the quota at minimum cost. One well: provably optimal. Many wells sharing a quota and interfering (Theis): exact MILP, with SA, SB and QAOA benchmarked. | Measured result: the exact solver proves the optimum at every size tested, so that's what ships. The quantum lane is kept as an honest benchmark (see *AWS Braket* below), not as the product. |

**Real vs. assumed, stated in the app:** weather, prices, tariffs, soil, satellite and aquifer data are
fetched live or archived, each labeled with its source and fetch time. The water quota is a what-if until
CONAGUA's REPDA volume can be loaded. A farm's CFE tariff and pump start hour come from the grower; when
they're missing, the plan says what it assumed.

Plans when a farm's wells should pump so the crop gets the water it needs, inside the CONAGUA
quota, at the lowest electricity cost (CFE Tarifa 9-N is half price from 00:00 to 08:00).

**The demo farm is real:** Huerta Tierra Blanca, ejido Mieleras, Matamoros, Coahuila. It is a 44.8 ha
pecan block (Wichita and Western Schley, 50 years old) on subsurface drip, irrigated daily from March to
November at about 5 mm/day, as published in Zermeño González et al. (2014), *Terra Latinoamericana*
32(1). Its position is published to the arc-minute (about ±1 km). The well's flow and power aren't
published, so they are derived from public data: peak-month crop need from the block's ERA5 climate and
FAO-56, depth to water from CONAGUA DR_0523, and a 60 % pump efficiency. Each derivation is written out in
`data/farm_profile.json`.

**How the plan works:**
- The plan always delivers the crop's water need (FAO-56 ETc for the day) unless the quota caps it.
  Savings come only from *when* the pump runs, compared with a fixed 08:00 timer delivering the same water.
- For one block and one well, the cheapest-hours plan is provably optimal, so no heuristic is needed.
- The QUBO engines (exact MILP, simulated bifurcation, simulated annealing, QAOA on Braket) are
  benchmarked on multi-well instances built from the real block's specs. That is the case they're for:
  several wells sharing one quota, as in a farm or an irrigation district.

The previous 8-well example farm on Chihuahua fields is kept in `data/farm_profile_demo.json`.

## Interface

Farmer-first, **Spanish by default** with an English toggle; every screen switches language. Works on a phone.

- **Hoy / Today** (for the grower):
  - the instruction itself, e.g. *"Prende la bomba a las 12 de la noche · Apágala a las 4:55 de la madrugada"*;
  - a 24-hour bar with the cheap-power hours shaded;
  - a **Send by WhatsApp** button that opens WhatsApp with the Spanish message ready for the field operator;
  - three plain answers: how much water, how much is saved, whether the quota is exceeded;
  - *¿Por qué este plan?* in everyday words;
  - the orchard on satellite imagery.
- **¿Y si…? / What if…?:** pick a day (today, a spring or summer day of last season, or any date), cut the
  water allowance, or add heat, and see the same plain view.
- **Detalles técnicos / Technical details:** hours and costs, ET₀/Kc/ETc, farm provenance, data-source
  status, the multi-well solver engine and charts, QAOA, and the CONAGUA CSV log.

Everything farm-specific on screen comes from the API, which reads `data/farm_profile.json` and the live
sources: farm name and location, crop, coordinates, price zone, aquifer, cheap-power hours and prices, and
the comparison timer. Swapping the farm profile changes the screens with no front-end edits. The front end
only holds the interface text in two languages.

The dispatch message is built in `backend/dispatch.py`. The WhatsApp button uses a `wa.me` link (the user
picks the contact); automatic sending would need the WhatsApp Business API.

## Farms and the assistant

- **Add a farm from the app** (*+ Agregar huerta*): name, municipality, a tap on the map, crop, irrigation
  method and hectares. Well flow (L/s) and pump power (HP) are optional:
  - flow is derived from the field's peak-month crop need (ERA5 climate at that point) delivered in 20 h;
  - power is derived from the depth to water;
  - both are labeled "derivado".
  Soil comes from SoilGrids at the point. The farm is live immediately, with no restart or deploy, and is
  stored in `results/farms/<id>/`. Weather, soil and frost dates follow the farm's coordinates. The CFE
  tariff is national; a CENACE zone and an aquifer code are optional and validated.
  - **Your tariff and your hours:** the form asks for the farm's CFE tariff (9-N or 9-CU) and the hour it
    starts pumping today. Savings are measured against that real schedule. Under 9-CU power costs the same
    at every hour, so the app says plainly that shifting saves $0 and the value is staying within quota.
    If either is left blank, the plan says what it assumed (9-N; an 8:00 start).
  - **Delete your farm:** creating a farm returns a one-time owner token (kept in the browser; only its
    SHA-256 is stored). `DELETE /api/farms/{id}` with `X-Owner-Token` removes it; the demo farm can't be
    deleted.
- **Tonight's plan:** once today's pumping and cheap window are over (America/Chihuahua time), *Hoy*
  shows tomorrow's plan from the forecast, titled "Plan para esta noche".
- **Ask Qaudal** (💬): a Spanish/English chat for the grower or field operator, powered by **Google
  Gemini** with tool calling (`backend/assistant.py`). The model never invents numbers. It calls the same
  planner as the dashboard (`get_plan`, `get_farm`, `get_data_sources`) for any day from the past up to
  6 days ahead (forecast), including what-ifs.
  - **Setup:** put `GEMINI_API_KEY=...` in a git-ignored `.env`. Optional: `GEMINI_MODEL`; by default the
    newest stable "flash" model available to the key is used.
  - **Public limits:** `QAUDAL_CHAT_HOURLY_PER_IP` (20) and `QAUDAL_CHAT_DAILY_CAP` (400).
  - **Deploy:** `deploy/redeploy.sh` copies `.env` to the server with mode 600.
  - **It drives the app (agent):** the farmer doesn't need to find buttons. Say *"quiero registrar mi
    huerta…"*, *"enséñame julio con 30 % menos agua"*, *"cámbiame a la otra huerta"* or *"en inglés"*, by
    typing or with 🎤 (the browser's speech recognition, es-MX). The model's UI tools (`show_screen`,
    `show_scenario`, `list_farms`, `switch_farm`, `set_language`, `find_place`, `fill_farm_form`,
    `register_farm`, `delete_farm`) come back to the page as `actions` that it performs on screen.
    Each message also sends what the screen shows (current tab, form open, the point the farmer pinned).
    - **No invented coordinates:** `find_place` (Open-Meteo geocoding / GeoNames) only centers the map on
      the town. The parcel point is always the farmer's own map tap or phone GPS, and `register_farm`
      refuses to run without one.
    - **Confirmation first:** the agent reads back a summary and registers only after a "sí". Fields the
      farmer doesn't know stay empty and are derived and labeled as usual. The owner token goes to the
      browser, never to the model.

## Satellite crop monitoring

For every plan the app looks at the field from space (`backend/satellite.py`):
- It takes the newest clear **Sentinel-2** scene (≤ 20 days old, < 20 % cloud) from **Microsoft Planetary
  Computer**, with no account or key, and measures the field's mean **NDVI**.
- NDVI is converted to canopy cover (Gutman & Ignatov 1998), then to a crop coefficient through FAO's
  density coefficient (Allen & Pereira 2009, FAO-56 crop heights).
- When the crop is visible, the measured Kc replaces FAO-56's calendar value, and the app says
  "el satélite vio tu huerta el …".
- When the registered point shows no canopy, the app keeps FAO-56 and warns that the location looks wrong.

Validated on a real pecan orchard near Delicias (OpenStreetMap): NDVI 0.77 in July → Kc 1.08, against FAO's
1.10 mid-season. It also showed something about the demo farm: at the published coordinates of Huerta
Tierra Blanca there is no orchard. NDVI there is about 0.13 even in July, and the 2 × 2 km around it is bare
too. The paper's arc-minute position doesn't land on the orchard, and the app says so.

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
  (`QAUDAL_ALLOW_BILLED=0`; the older `ACUIFERO_*` names still work), and the SV1 price uses its labeled fallback.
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
| CONAGUA SIGAGIS `Acuiferos_DMA_17092020` | aquifer balances (0523 from DR_0523, 2002, until SIGAGIS is reachable) | live | live |
| CENACE SW-PEND | hourly day-ahead price, zones LAGUNA (the farm) and CHIHUAHUA / CUAUHTEMOC | live | archive |
| CFE tariff pages (9-N, 9-CU) | MXN/kWh for that month; night = 00:00–08:00 | live | archive (that month/year) |
| Frankfurter (ECB) | USD → MXN | live | archive |
| AWS Price List API | SV1 USD/min | live | live |

Published sources:

| Source | Used for |
|---|---|
| Zermeño González et al. 2014 (*Terra Latinoamericana* 32(1)) | the farm: location, block size, trees, drip practice, season |
| CONAGUA DR_0523 (Principal-Región Lagunera) | depth to water (140 m, Torreón–Matamoros zone) for the derived pump power |
| OpenStreetMap (Overpass) | field boundaries for the example 8-well farm (`farm_profile_demo.json`) |
| ISRIC SoilGrids v2 | field capacity and wilting point at each field |
| FAO-56 Tables 11–12 | seasonal crop coefficient for the plan date (out of season → no irrigation demand) |
| FAO Irrigation Water Management TM4; Playán et al. 2005 | water reaching the crop: drip 90 %, surface 60 %; sprinkler/micro-sprinkler 84.6 % by day vs 91.5 % at night (day/night from live solar radiation) |
| CONAGUA DR_0523 (Lagunera) and DR_0831 (Meoqui-Delicias) | transmissivity and storativity for Theis well interference, per aquifer (0523 T units inferred as m²/s) |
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

## Results

**Real block** (CFE 9-N, live or archived data):

| Day | Stage (FAO-56) | Crop need | Pumping | Saving vs fixed 08:00 timer |
|---|---|---|---|---|
| 28 Nov 2026 (live) | post-harvest | 1,064 m³ | 4.8 h, all at night | $276 (50 %) |
| 15 Apr 2025 | before bud break | 2,001 m³ | 9.0 h | $449 (44 %) |
| 15 Jul 2025 | mid-season | 2,968 m³ | 13.3 h | $449 (30 %) |
| 15 Jul 2025, 70 % quota | mid-season | 2,968 m³ (2,077 allowed) | 9.3 h | $449 (43 %) |

The saving tops out at 8 night hours × ($0.74 − $0.37)/kWh × 151.7 kW ≈ $449/day.

**Multi-well benchmark** (synthetic wells with the real block's specs, 15 Jul 2025, 60 % quota): the
exact MILP proves the optimum at every size tested, up to 250 wells (1,000 variables) in 0.9 s. Simulated
annealing reaches 0.94–1.00 of it, simulated bifurcation 0.89–0.99, QAOA 0.99–1.00 at 12–20 qubits, and
rule-based greedy 0.68–0.78. In earlier, tighter configurations (smaller wells, so more windows needed)
the MILP could not finish in 2 s at 250 wells and the router handed off to simulated bifurcation. That
handoff depends on the instance, and the dashboard reports whatever the current benchmark shows.

