Build a complete, runnable Python + Next.js (or single-file FastAPI + HTML/Tailwind/Chart.js if faster to launch in 1 command) prototype for a Hybrid Quantum-Classical Irrigation & Aquifer Quota Optimizer tailored to Chihuahua, Mexico (Delicias / Meoqui-Delicias / Cuauhtémoc agricultural corridors).

### 1. Project Architecture & Files
Create a clean, modular repository:
- `backend/data_pipeline.py`: Live REST data ingestion with automatic fallback caching so the demo never hangs if a government endpoint is slow:
  1. **Open-Meteo API** (`https://api.open-meteo.com/v1/forecast`): Fetch live 24-hour `et0_fao_evapotranspiration`, `soil_moisture_3_to_9cm`, and `temperature_2m` for Delicias (`28.19, -105.47`), Meoqui (`28.27, -105.48`), and Cuauhtémoc (`28.40, -106.86`).
  2. **CONAGUA SIGAGIS ArcGIS REST** (`https://sigagis.conagua.gob.mx/ArcGIS/rest/services/Contexto_hidrogr%C3%A1fico/MapServer/7/query?where=CLV_ACUI+LIKE+'08%25'&outFields=*&returnGeometry=false&f=json`): Fetch real Chihuahua aquifer metadata (extraction vs. recharge deficit). Include a cached fallback dictionary of real CONAGUA Chihuahua deficit values (`0805` Chihuahua-Sacramento, `0831` Meoqui-Delicias, `0807` Cuauhtémoc).
  3. **CENACE SW-PML API** (`https://ws01.cenace.gob.mx:8082/SWPML/SIM/SIN/MDA/...`): Attempt to fetch live hourly Locational Marginal Prices (MXN/MWh) for Chihuahua (`08CHU-115`), with a clean fallback to the official CRE CFE agricultural/industrial time-of-use tariff curve (Base, Intermedio, Punta).

- `backend/qubo_solver.py`:
  - Formulate the discrete pump-scheduling & water-quota allocation QUBO over $N$ binary variables $x_{i,t} \in \{0,1\}$ (irrigate parcel $i$ during tariff window $t$). Support scaling $N \in \{12, 20, 28, 32\}$ qubits (e.g., 7–8 orchard blocks $\times$ 4 tariff blocks = 28–32 qubits).
  - Encode three terms into the QUBO matrix $Q$:
    1. **Crop Evapotranspiration Stress Reward:** $-w_1 \sum_{i,t} \text{ET}_{0,i,t} \cdot (1 - \text{soil\_moisture}_{i,t}) \cdot x_{i,t}$
    2. **Electricity Pumping Cost:** $+w_2 \sum_{i,t} P_t \cdot E_i \cdot x_{i,t}$
    3. **Hard Aquifer Extraction Cap Penalty:** $+\lambda \left(\sum_{i,t} V_i x_{i,t} - Q_{\max}\right)^2$
  - Implement **Amazon Braket QAOA (`p=2`)** using `amazon-braket-sdk` targeting `arn:aws:braket:::device/quantum-simulator/amazon/sv1` (with automatic fallback to Braket `LocalSimulator` if AWS credentials or `SV1` are unreachable, plus an optional flag `--qpu` for Rigetti Cepheus). Use analytical linear-ramp QAOA angles $(\gamma, \beta)$ or fast SPSA warm-start so 28–32 qubit execution completes in a single circuit batch without API round-trip latency bottlenecks.

- `backend/benchmarks.py`:
  - Run head-to-head benchmarks on the exact same QUBO instance comparing:
    1. **Unoptimized Baseline** (irrigate during daytime peak hours without quota awareness)
    2. **Classical Greedy Heuristic** (standard ag-software rule-based scheduler)
    3. **Classical Simulated Annealing** (`neal` or custom numpy SA)
    4. **Quantum QAOA (AWS Braket SV1)**
  - Output concrete business & scaling metrics:
    - CFE Electricity Cost Saved (MXN & %)
    - Conagua Aquifer Quota Violation ($\text{m}^3$ over $Q_{\max}$)
    - Approximation Ratio & Classical Statevector Memory Footprint ($2^N \times 16$ bytes) vs. Polynomial Circuit Depth across $N=12, 20, 28, 32$ qubits.

- `backend/main.py` & `frontend/`:
  - FastAPI backend exposing `/api/live-data`, `/api/optimize`, and `/api/benchmark`.
  - Single-page frontend (serve static HTML/Tailwind/Chart.js directly from FastAPI on port 8000 so everything runs with one `uvicorn` command—no separate Node build step needed).
  - **Visual Design Rules:** Strict minimalist tritone palette (`#111111` background, `#ffd580` primary accent, `#ffe4a3` secondary highlight, crisp 1px borders, monospace numbers, zero clutter, zero stock imagery).
  - **Interactive Controls:** Sliders for **Aquifer Extraction Cap ($Q_{\max}$ % of demand)**, **Heatwave / $ET_0$ Multiplier**, and **Qubit Scale ($12, 20, 28, 32$ qubits)**, plus a toggle between `Braket LocalSimulator` and `AWS Braket SV1`.
  - **Dashboard Visualizations:**
    1. Live Chihuahua telemetry bar (Delicias $ET_0$, soil moisture, active CFE/CENACE tariff MXN/MWh, CONAGUA aquifer deficit status).
    2. Schedule Heatmap (Parcels $\times$ Tariff Windows showing optimal pump activation).
    3. Business Viability Cards (MXN Saved/Month, Quota Compliance %, Estimated AWS Braket Compute Cost vs. Customer SaaS ROI).
    4. Scaling Chart comparing Classical vs. QAOA Approximation Ratio under tight drought constraints and $2^N$ statevector memory growth.

### 2. Execution Requirements
- Generate `requirements.txt` (`fastapi`, `uvicorn`, `requests`, `numpy`, `scipy`, `amazon-braket-sdk`, `pydantic`).
- Include a `README.md` with exact terminal commands to install dependencies, configure AWS credentials for `us-east-1`, and start the app in under 60 seconds.
- Write clean, fully working code with no `TODO` placeholders—verify that `python -m backend.benchmarks` and `uvicorn backend.main:app --port 8000` run cleanly out of the box.
