"""FastAPI app: farms, daily plans, the Gemini assistant, optimization and benchmark endpoints, and the dashboard.

    uvicorn backend.main:app --port 8000
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader (KEY=VALUE lines). Never overrides variables already set."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv(ROOT / ".env")

from . import qubo_solver as qs  # noqa: E402
from .assistant import ChatError, chat as assistant_chat, read_bill  # noqa: E402
from .benchmarks import BENCH_FILE, compare, run_benchmark, trained_angles  # noqa: E402
from .data_pipeline import MAX_FUTURE_DAYS, get_live_data, today  # noqa: E402
from .dispatch import build_block_dispatch, build_dispatch  # noqa: E402
from .farm import create_farm, list_farms, load_profile  # noqa: E402
from .plan import plan_block  # noqa: E402

FRONTEND = ROOT / "frontend" / "index.html"

# Billed or CPU-heavy actions (AWS Braket SV1/QPU runs, benchmark re-runs) are off unless explicitly enabled.
ALLOW_BILLED = os.environ.get("QAUDAL_ALLOW_BILLED", os.environ.get("ACUIFERO_ALLOW_BILLED", "0")) == "1"

app = FastAPI(title="Qaudal — pump planning, farm registry and assistant")
_jobs: dict[str, dict] = {}
_lock = threading.Lock()


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "unknown")


def _day(s: str | None):
    """Validate a plan date: any past day (archive) up to MAX_FUTURE_DAYS ahead (forecast)."""
    from datetime import date, timedelta
    if not s:
        return None
    try:
        d = date.fromisoformat(s)
    except ValueError:
        raise HTTPException(400, "Fecha inválida (usa AAAA-MM-DD).")
    if d > today() + timedelta(days=MAX_FUTURE_DAYS):
        raise HTTPException(400, f"Solo hay pronóstico hasta {MAX_FUTURE_DAYS} días adelante.")
    return d


def _farm(farm_id: str | None) -> str | None:
    if not farm_id:
        return None
    try:
        load_profile(farm_id)
    except Exception:
        raise HTTPException(404, "Huerta no encontrada.")
    return farm_id


# ---------------------------------------------------------------- farms

class FarmIn(BaseModel):
    name: str = Field(..., min_length=2, max_length=80)
    location_label: str = Field(..., min_length=2, max_length=120)
    lat: float
    lon: float
    crop: str
    irrigation_method: str
    area_ha: float = Field(..., gt=0)
    flow_ls: float | None = None          # well flow, litres per second (if known)
    pump_hp: float | None = None          # pump power, HP (if known)
    depth_m: float | None = None          # approximate depth to water, m (if HP unknown)
    cenace_zone: str | None = None
    aquifer: str | None = None
    cfe_tariff: Literal["9N", "9CU"] | None = None       # the farm's CFE agricultural tariff, if known
    current_start_h: int | None = Field(None, ge=0, le=23)  # when the farm starts pumping today


@app.get("/api/farms")
def farms():
    return list_farms()


@app.post("/api/farms")
def add_farm(spec: FarmIn, request: Request):
    from .farm import check_creation_rate
    try:
        check_creation_rate(_client_ip(request))
    except PermissionError as e:
        raise HTTPException(429, str(e))
    if spec.cenace_zone:   # validate the load zone against CENACE itself
        from .data_pipeline import fetch_cenace_prices
        if fetch_cenace_prices(spec.cenace_zone.strip().upper())["source"] == "fallback":
            raise HTTPException(400, f"CENACE no reconoce la zona de carga «{spec.cenace_zone}». Déjala vacía para usar la tarifa CFE.")
    try:
        return create_farm(spec.model_dump())
    except (ValueError, KeyError) as e:
        raise HTTPException(400, str(e))


@app.delete("/api/farms/{farm_id}")
def remove_farm(farm_id: str, request: Request):
    from .farm import delete_farm
    try:
        delete_farm(_farm(farm_id), request.headers.get("x-owner-token", ""))
    except PermissionError as e:
        raise HTTPException(403, str(e))
    return {"deleted": farm_id}


# ---------------------------------------------------------------- plans

class PlanRequest(BaseModel):
    farm_id: str | None = None
    cap_pct: float = Field(100, ge=20, le=120)
    et0_mult: float = Field(1.0, ge=0.5, le=3.0)
    pricing: Literal["cenace", "cfe9n", "cfe9cu"] | None = None   # None = the farm's registered tariff
    baseline_start_h: int | None = Field(None, ge=0, le=23)       # None = the farm's registered pumping hour
    date: str | None = None


@app.post("/api/plan")
def plan(req: PlanRequest):
    """Daily pump plan for one farm: exact, hour by hour. Past days use archives; future days the forecast."""
    live = get_live_data(_day(req.date), _farm(req.farm_id))
    p = plan_block(live, req.cap_pct, req.et0_mult, req.pricing, req.baseline_start_h)
    p["dispatch"] = build_block_dispatch(p)
    return p


@app.get("/api/live-data")
def live_data(date: str | None = None, farm_id: str | None = None):
    return get_live_data(_day(date), _farm(farm_id))


# ---------------------------------------------------------------- assistant (Gemini)

class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field(..., max_length=2000)


class UiState(BaseModel):
    """What the farmer's screen shows right now, so the assistant can act on it (never invents coordinates)."""
    screen: Literal["hoy", "whatif", "tech"] = "hoy"
    farm_form_open: bool = False
    picked: list[float] | None = Field(None, min_length=2, max_length=2)   # [lat, lon] the farmer pinned (map tap or GPS)
    picked_by: Literal["map", "gps"] | None = None


class ChatIn(BaseModel):
    farm_id: str | None = None
    lang: Literal["es", "en"] = "es"
    messages: list[ChatMessage] = Field(..., min_length=1, max_length=30)
    ui: UiState | None = None


@app.post("/api/chat")
def chat(req: ChatIn, request: Request):
    try:
        return assistant_chat([m.model_dump() for m in req.messages], _farm(req.farm_id), req.lang, _client_ip(request),
                              req.ui.model_dump() if req.ui else {})
    except ChatError as e:
        raise HTTPException(e.status, str(e))


@app.post("/api/bill")
async def bill(request: Request):
    """CFE bill photo/PDF (raw body, Content-Type = the file's type) → tariff, period, kWh, amount. Not stored."""
    data = await request.body()
    mime = request.headers.get("content-type", "").split(";")[0].strip().lower()
    try:
        return read_bill(data, mime, _client_ip(request))
    except ChatError as e:
        raise HTTPException(e.status, str(e))


# ---------------------------------------------------------------- multi-well engine

class OptimizeRequest(BaseModel):
    farm_id: str | None = None
    n_qubits: Literal[12, 20, 28, 32] = 32
    cap_pct: float = Field(100, ge=20, le=120)
    et0_mult: float = Field(1.0, ge=0.5, le=3.0)
    date: str | None = None
    pricing: Literal["cenace", "cfe9n"] = "cfe9n"
    backend: Literal["off", "local", "sv1"] = "off"  # QAOA quantum lane


def _optimize(req: OptimizeRequest) -> dict:
    live = get_live_data(_day(req.date), _farm(req.farm_id))
    tr = trained_angles(live, req.cap_pct, req.et0_mult, req.pricing) if req.backend != "off" else None
    angles = {"gammas": tr["gammas"], "betas": tr["betas"]} if tr else None
    backend = None if req.backend == "off" else req.backend
    if backend == "local" and req.n_qubits > qs.LOCAL_MAX_QUBITS:
        backend = "cache"
    res = compare(req.n_qubits, live, req.cap_pct, req.et0_mult, req.pricing, qaoa_backend=backend, angles=angles)
    res["training"] = tr
    res["aws_credentials"] = qs.aws_available()
    res["dispatch"] = build_dispatch(res, res["router"]["engine"])
    return res


def _run_job(job_id: str, req: OptimizeRequest) -> None:
    try:
        result = _optimize(req)
        with _lock:
            _jobs[job_id] = {"status": "done", "result": result}
    except Exception as e:
        with _lock:
            _jobs[job_id] = {"status": "error", "error": str(e)}


@app.post("/api/optimize")
def optimize(req: OptimizeRequest):
    """Local runs return the result directly; SV1 runs return a job id to poll at /api/jobs/{id}."""
    if req.backend == "sv1":
        if not ALLOW_BILLED:
            raise HTTPException(403, "AWS Braket SV1 runs are disabled on this deployment (they are billed).")
        if not qs.aws_available():
            raise HTTPException(400, "AWS credentials not found.")
        job_id = uuid.uuid4().hex[:12]
        with _lock:
            _jobs[job_id] = {"status": "running"}
        threading.Thread(target=_run_job, args=(job_id, req), daemon=True).start()
        return {"job_id": job_id, "status": "running"}
    return {"status": "done", "result": _optimize(req)}


@app.get("/api/jobs/{job_id}")
def job(job_id: str):
    with _lock:
        if job_id not in _jobs:
            raise HTTPException(404, "unknown job")
        return _jobs[job_id]


@app.get("/api/benchmark")
def benchmark(refresh: bool = False):
    """Scaling benchmark. Cached in results/benchmark.json; ?refresh=true reruns (only with billing allowed)."""
    import json
    if (refresh and ALLOW_BILLED) or not BENCH_FILE.exists():
        return run_benchmark(verbose=False)
    return json.loads(BENCH_FILE.read_text())


# ---------------------------------------------------------------- pages

@app.get("/")
def index():
    return FileResponse(FRONTEND)


@app.get("/api/config")
def config():
    return {"allow_billed": ALLOW_BILLED, "assistant": bool(os.environ.get("GEMINI_API_KEY")),
            "max_future_days": MAX_FUTURE_DAYS}
