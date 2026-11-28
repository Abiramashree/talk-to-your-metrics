"""The web app: the page, the agent, REST and MCP over HTTP.

    uvicorn ttym.api:app       # page at /, REST at /metrics /dimensions /query, MCP at /mcp

Hosting settings (environment variables):
    TTYM_PUBLIC_HOST     the public host name, e.g. talk-to-your-metrics-xyz.a.run.app; MCP accepts it
                         in addition to localhost
    TTYM_BEHIND_PROXY=1  behind Cloud Run: identify clients by the last X-Forwarded-For entry, the
                         address Cloud Run's front end appends (earlier entries can be forged)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import pathlib
import time
from collections import defaultdict, deque
from typing import Any

from fastapi import FastAPI, Query as Param, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from mcp.server.transport_security import TransportSecuritySettings
from starlette.routing import Route
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ttym.agent import CHAT_SYSTEM, ask
from ttym.core import Filter, Query, QueryError, SemanticLayer
from ttym.llm import LLM, LLMError, QuotaExhausted, load_env
from ttym.mcp_server import FilterIn, Name, build_server

ROOT = pathlib.Path(__file__).resolve().parents[2]
WEB = ROOT / "web"
load_env(ROOT / ".env")

ASK_PER_IP = int(os.environ.get("TTYM_ASK_PER_IP", "10"))  # per 10 minutes
ASK_PER_DAY = int(os.environ.get("TTYM_ASK_PER_DAY", "40"))  # whole site; Groq free tier ≈ 46 questions/day
ASK_TIMEOUT = 90
DAILY_CAP_MESSAGE = "The free LLM limit for today is used up, sorry. The query panel still works."
QUOTA_MESSAGE = "The free LLM limit is used up for now, sorry. Try again later; the query panel still works."

NO_ANSWER_MESSAGE = "Couldn't answer that one. Try rephrasing it, or build it in the query panel."
log = logging.getLogger("ttym")

PUBLIC_HOST = os.environ.get("TTYM_PUBLIC_HOST", "").strip()
BEHIND_PROXY = os.environ.get("TTYM_BEHIND_PROXY") == "1"


def mcp_security(public_host: str = "") -> TransportSecuritySettings:
    """DNS rebinding protection: MCP answers only requests addressed to localhost or our public host."""
    hosts = ["127.0.0.1:*", "localhost:*", "[::1]:*"]
    origins = ["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
    if public_host:
        hosts.append(public_host)
        origins.append(f"https://{public_host}")
    return TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=hosts, allowed_origins=origins)


layer = SemanticLayer(bare=os.environ.get("TTYM_BARE") == "1")
mcp = build_server(layer)
# Stateless: each MCP request stands alone, so nothing is lost when Cloud Run replaces an instance.
mcp_app = mcp.streamable_http_app(stateless_http=True, transport_security=mcp_security(PUBLIC_HOST))


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    async with mcp.session_manager.run():
        yield


app = FastAPI(title="talk-to-your-metrics", lifespan=lifespan, docs_url="/docs", redoc_url=None)
app.router.routes.extend(mcp_app.routes)  # POST /mcp
# Serve /mcp/ too, instead of redirecting to /mcp: behind Cloud Run's proxy the app sees plain http,
# so the default trailing-slash redirect would send clients to an http:// address.
app.router.routes.extend(Route("/mcp/", endpoint=r.endpoint) for r in mcp_app.routes if getattr(r, "path", "") == "/mcp")
app.mount("/static", StaticFiles(directory=WEB / "static"), name="static")


MAX_BODY = 64 * 1024


@app.middleware("http")
async def security_headers(request: Request, call_next):
    if request.method == "POST":
        length = request.headers.get("content-length")
        if length is None or not length.isdigit():
            return JSONResponse(status_code=411, content={"error": "A Content-Length header is required."})
        if int(length) > MAX_BODY:
            return JSONResponse(status_code=413, content={"error": "Request body too large."})
        if request.url.path in ("/mcp", "/mcp/"):  # MCP clients get the same per-visitor cap as the query panel
            refused = mcp_limiter.allow(_client(request))
            if refused:
                return JSONResponse(status_code=429, content={"error": refused})
    response = await call_next(request)
    if not request.url.path.startswith("/docs"):
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'; object-src 'none'"
        )
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if request.url.path in ("/ask", "/query"):
        response.headers["Cache-Control"] = "no-store"
    elif request.url.path == "/" or request.url.path == "/chat" or request.url.path.startswith("/static/"):
        # revalidate every time (a cheap 304 when unchanged), so a deploy never leaves visitors on old code
        response.headers["Cache-Control"] = "no-cache"
    return response


class Limiter:
    """In-memory limits: per client per 10 minutes, and for the whole site per day."""

    WINDOW = 600  # seconds
    MAX_CLIENTS = 5000  # beyond this many tracked clients, forget the ones idle for a whole window

    def __init__(self, per_ip: int, per_day: int, busy: str = "Too many questions in a short time. Try again in a few minutes.",
                 full: str = DAILY_CAP_MESSAGE) -> None:
        self.per_ip, self.per_day, self.busy, self.full = per_ip, per_day, busy, full
        self.recent: dict[str, deque] = defaultdict(deque)
        self.day, self.today_count = time.strftime("%Y-%m-%d"), 0

    def allow(self, client: str) -> str | None:
        now = time.time()
        if time.strftime("%Y-%m-%d") != self.day:
            self.day, self.today_count = time.strftime("%Y-%m-%d"), 0
        if self.today_count >= self.per_day:
            return self.full
        if len(self.recent) > self.MAX_CLIENTS:
            for key in [k for k, h in self.recent.items() if not h or now - h[-1] > self.WINDOW]:
                del self.recent[key]
        hits = self.recent[client]
        while hits and now - hits[0] > self.WINDOW:
            hits.popleft()
        if len(hits) >= self.per_ip:
            return self.busy
        hits.append(now)
        self.today_count += 1
        return None


limiter = Limiter(ASK_PER_IP, ASK_PER_DAY)
_BUSY = "Too many requests in a short time. Try again in a few minutes."
_FULL = "The demo's daily request limit is reached. Try again tomorrow."
query_limiter = Limiter(per_ip=int(os.environ.get("TTYM_QUERY_PER_IP", "300")),
                        per_day=int(os.environ.get("TTYM_QUERY_PER_DAY", "50000")), busy=_BUSY, full=_FULL)
mcp_limiter = Limiter(per_ip=int(os.environ.get("TTYM_MCP_PER_IP", "300")),
                      per_day=int(os.environ.get("TTYM_MCP_PER_DAY", "50000")), busy=_BUSY, full=_FULL)


def _client(request: Request) -> str:
    if BEHIND_PROXY:
        forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
        if forwarded:
            return forwarded
    return request.client.host if request.client else "unknown"


class QueryIn(BaseModel):
    metrics: list[Name] = Field(min_length=1, max_length=10)
    group_by: list[Name] = Field(default_factory=list, max_length=5)
    filters: list[FilterIn] = Field(default_factory=list, max_length=10)
    start: Name | None = None
    end: Name | None = None
    order_by: list[Name] = Field(default_factory=list, max_length=5)
    limit: int | None = None


class PreviousIn(BaseModel):
    """The last question in the conversation and the query behind its answer (as shown, edits included)."""
    question: str = Field(min_length=1, max_length=300)
    query: QueryIn | None = None


class AskIn(BaseModel):
    question: str = Field(min_length=3, max_length=300)
    previous: PreviousIn | None = None


@app.exception_handler(QueryError)
async def query_error(_, exc: QueryError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": str(exc)})


@app.api_route("/health", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/healthz", methods=["GET", "HEAD"], include_in_schema=False)
def healthz() -> PlainTextResponse:
    """Liveness for Cloud Run's startup probe and uptime pings: no page, model or query work.
    /health is the public one: Cloud Run's front end answers paths ending in "z" itself (a documented known issue).
    HEAD is allowed here and on the pages because uptime monitors (UptimeRobot) check with HEAD."""
    return PlainTextResponse("ok")


@app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/chat", methods=["GET", "HEAD"], include_in_schema=False)
def page() -> FileResponse:
    return FileResponse(WEB / "index.html")


@app.get("/metrics")
def metrics() -> dict[str, Any]:
    return layer.list_metrics()


@app.get("/dimensions")
def dimensions(metrics: list[Name] = Param(min_length=1, max_length=10)) -> dict[str, Any]:
    return layer.get_dimensions(metrics)


@app.post("/query")
def query(body: QueryIn, request: Request) -> Any:
    refused = query_limiter.allow(_client(request))
    if refused:
        return JSONResponse(status_code=429, content={"error": refused})
    return layer.query(
        Query(
            metrics=body.metrics,
            group_by=body.group_by,
            filters=[Filter(f.dimension, f.operator, f.value) for f in body.filters],
            start=body.start,
            end=body.end,
            order_by=body.order_by,
            limit=body.limit,
        )
    )


@app.post("/ask")
async def ask_question(body: AskIn, request: Request) -> JSONResponse:
    origin = request.headers.get("origin")
    if origin and origin.split("://", 1)[-1] != request.headers.get("host"):
        return JSONResponse(status_code=403, content={"error": "Cross-site requests are not allowed."})
    refused = limiter.allow(_client(request))
    if refused:
        return JSONResponse(status_code=429, content={"error": refused})
    try:
        llm = LLM()
        previous = None
        if body.previous:
            previous = {"question": body.previous.question.strip(),
                        "query": body.previous.query.model_dump(exclude_defaults=True) if body.previous.query else None}
        out = await asyncio.wait_for(ask(body.question.strip(), mcp, llm, CHAT_SYSTEM, previous=previous), timeout=ASK_TIMEOUT)
    except QuotaExhausted:
        return JSONResponse(status_code=503, content={"error": QUOTA_MESSAGE})
    except LLMError:
        return JSONResponse(status_code=503, content={"error": "The assistant can't be reached right now. The query panel still works."})
    except TimeoutError:
        return JSONResponse(status_code=504, content={"error": "The assistant took too long to answer. Try again in a minute."})
    if out.get("final") is None:
        # Why it failed and which tools ran; the question text itself is not logged.
        log.warning("no answer: %s; tools: %s", out.get("error"), [step["tool"] for step in out.get("trace", [])])
        return JSONResponse(status_code=502, content={"error": NO_ANSWER_MESSAGE})
    return JSONResponse({"final": out["final"], "working": working(out["trace"])})


def working(trace: list[dict]) -> dict | None:
    """What the page shows for an answer: the last successful metric query, editable, plus the agent's steps."""
    steps = [{"tool": s["tool"], "arguments": s["arguments"], "ok": not (isinstance(s["result"], dict) and "error" in s["result"])}
             for s in trace]
    for step in reversed(trace):
        result = step["result"]
        if step["tool"] == "query_metrics" and isinstance(result, dict) and "sql" in result:
            args = step["arguments"]
            return {
                "query": {
                    "metrics": args.get("metrics") or [],
                    "group_by": args.get("group_by") or [],
                    "filters": args.get("filters") or [],
                    "start": args.get("start"),
                    "end": args.get("end"),
                    "order_by": args.get("order_by") or [],
                    "limit": args.get("limit"),
                },
                "definitions": result.get("definitions", {}),
                "columns": result["columns"],
                "rows": result["rows"],
                "truncated": result.get("truncated", False),
                "sql": result["sql"],
                "steps": steps,
            }
    return {"query": None, "steps": steps} if steps else None
