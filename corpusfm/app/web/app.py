"""CORPUSfm FastAPI application factory."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from corpusfm.app.web.auth import session_secret, SESSION_IDLE_TIMEOUT
from corpusfm.app.web.routes.pages import router as pages_router
from corpusfm.app.web.routes.api import router as api_router
from corpusfm.app.web.routes.oauth import router as oauth_router

_STATIC_DIR = Path(__file__).parent / "static"
_TEMPLATES_DIR = Path(__file__).parent / "templates"


class _ExactMcpPathIsNotARedirect:
    """Serve the canonical `…/mcp` without Starlette's mount redirect (packet 1329).

    Root-path aware: behind the FMS proxy (and under `--root-path`) the scope path carries the mount
    prefix, so the comparison is made on the ROUTED path — the same distinction `deployment.route_path`
    draws for the deployment gate. Everything but that one exact path passes through untouched."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http":
            root = scope.get("root_path") or ""
            path = scope.get("path") or ""
            routed = path[len(root):] if root and path.startswith(root) else path
            if routed == "/mcp":
                scope = dict(scope, path=f"{root}/mcp/", raw_path=f"{root}/mcp/".encode())
        await self.app(scope, receive, send)


def _build_mcp_app():
    """The folded-in MCP as a mountable ASGI app — stateless streamable-HTTP — or None.

    Mounted at /mcp → served behind the FMS proxy at /corpusfm/mcp. Stateless (json_response)
    ⇒ no in-memory session, so it's multi-worker-safe and proxies as plain request/response
    (no SSE buffering to configure).

    FAIL-CLOSED in server mode, and the guarantee MOVED (packet 1258). It used to be *not mounted
    without a token*: no server-wide credential existed to hold, so the absence of one meant no
    endpoint. With MCP access now user-account-centric, the endpoint always mounts on a deployed box
    and REFUSES — `_build_auth()` returns a verifier unconditionally in server mode, and every request
    without a credential belonging to a named user gets 401. There is no state in which /corpusfm/mcp
    answers an anonymous caller. A from-source dev run (LocalBackend, loopback) is the one
    unauthenticated path, exactly as before.

    ONE DECISION SITE, and it stays that way. Status surfaces that each re-derived the mount from the
    mode plus a token found in `.mcp_env` or the environment disagreed with the real mount in BOTH
    directions; this function is the only place the decision is made, so it is the only place that
    states it.
    """
    from starlette.middleware import Middleware
    from starlette.middleware.cors import CORSMiddleware
    from corpusfm.server import mcp_status
    from corpusfm.mcp.server import mcp as _mcp
    # CORS for BROWSER-ORIGIN MCP clients (packet 1327). VS Code's Copilot Agent Host (the client
    # Copilot chat calls tools through) and MCP Inspector-in-a-browser use the renderer's fetch, so a
    # preflight on /mcp/ must answer and the 401 must EXPOSE WWW-Authenticate or discovery can never
    # start — measured 2026-08-23: OPTIONS /mcp/ was 405 and the Agent Host's Sign In did nothing.
    # Node/Rust clients (Claude Code, Codex, VS Code core) never noticed because they enforce no CORS.
    # `*` without credentials exposes nothing new: every call still needs a bearer or OAuth token.
    # The proxy include must stop FMS's nginx stacking its own ACAO on top (proxy half, same packet).
    cors = Middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Accept",
                       "Mcp-Protocol-Version", "Mcp-Session-Id", "Last-Event-ID"],
        expose_headers=["Mcp-Session-Id", "WWW-Authenticate"],
        max_age=600,
    )
    app = _mcp.http_app(path="/", stateless_http=True, json_response=True, middleware=[cors])
    from corpusfm.mcp.server import challenge_missing_credentials, point_challenge_at_canonical_resource
    point_challenge_at_canonical_resource(app)
    challenge_missing_credentials(app)
    mcp_status.record_mounted(_mcp)
    return app


def _enforce_single_worker() -> None:
    """Refuse a multi-worker launch (packet 063). The QUEUE workers drain their type FIFO in-process;
    a second worker would fork the queue — two worker sets racing the same records, double AI spend.
    Reads WEB_CONCURRENCY (the gunicorn/uvicorn standard). A manual multi-PROCESS
    launch (a second bare `python -m …`) isn't caught here — a PID/advisory lock would; left as a
    documented follow-up. Raises RuntimeError so a misconfigured launch dies loudly at startup."""
    import os
    from corpusfm.server import queue_workers
    try:
        workers = int(os.environ.get("WEB_CONCURRENCY", "1") or "1")
    except ValueError:
        workers = 1
    queue_workers.assert_single_worker(workers)


def _make_lifespan(mcp_app):
    @asynccontextmanager
    async def _lifespan(app: FastAPI):
        from corpusfm.logging_config import setup_logging
        setup_logging()
        from corpusfm.app.web.routes.api.generate import accept_generations
        accept_generations()
        # Publish the informational post-update notice off the startup path. This never opens storage,
        # resets the index, or enqueues derived work; real migrations receive their own lifecycle.
        try:
            import threading
            from corpusfm.server import update_notice

            def _run_update_flow():
                try:
                    result = update_notice.run_update_flow()
                    if not result.get("ok"):
                        logging.getLogger(__name__).warning(
                            "post-update notice was not published: %s", result.get("error"))
                except Exception:
                    logging.getLogger(__name__).warning("post-update notice failed", exc_info=True)
            threading.Thread(target=_run_update_flow, name="cfm-update-notice", daemon=True).start()
        except Exception:
            logging.getLogger(__name__).warning("post-update notice skipped", exc_info=True)
        # The build/schema probe lives in the startup authority (packet 1361-01, rounds 3 and 11).
        # It used to sit here and fail open on any exception — recording "the schema matches" for a
        # box whose FileMaker could not be read at all, which is the one answer that is certainly
        # unfounded. It is now `startup._stage_schema_probe`, where an unreadable probe stops the
        # attempt and a PROVEN mismatch pauses the process outright.
        # Sweep orphaned Explorer/Diff preview temp dirs: the task→path map is in-memory, so every
        # /tmp/corpusfm_{explorer,diff}_* from before this process is now unreachable. Clears the
        # accumulated backlog on every boot. Never fails startup.
        try:
            from corpusfm.app.web._temp_cleanup import sweep_preview_temp
            sweep_preview_temp()
        except Exception:
            logging.getLogger(__name__).debug("startup preview-temp sweep skipped", exc_info=True)
        # Clear the reabsorb staging dir: tokens are request-scoped, so every staged .artifact from
        # before this process is orphaned once we restart. Never fails startup.
        try:
            from corpusfm.app.web import _reabsorb_staging
            _reabsorb_staging.sweep()
        except Exception:
            logging.getLogger(__name__).debug("startup reabsorb-staging sweep skipped", exc_info=True)
        # Refuse a multi-worker launch (packet 063) — DELIBERATELY outside every try/except so it
        # dies LOUDLY. Both background queues keep running-state in-process; a second worker would
        # fork the queue (two drainers, split state, double AI spend).
        #
        # MOVED AHEAD OF THE CONVERSION BY PACKET 1372-01. It used to sit just above the Queue
        # workers, which was sufficient while everything before it only READ. The storage-readiness
        # step below now re-keys JOB records, and under `WEB_CONCURRENCY=2` every forked worker runs
        # this lifespan: they would each have converted concurrently and only then died on this
        # check. Refusing first costs nothing and removes the race. (It still does not catch a second
        # bare `python -m` process — that remains the documented follow-up in `_enforce_single_worker`
        # — but it does catch the misconfiguration this function exists for.)
        _enforce_single_worker()
        # ── STARTUP READINESS — ONE RETRYABLE PREREQUISITE STATE MACHINE (packet 1361-01) ────
        # The chain itself lives in `corpusfm.server.startup`, not inline here, because the initial
        # attempt and every PRE-STARTUP recovery attempt must be the same operation: the coordinator
        # cannot rerun a sequence that only exists inside a lifespan it is not in.
        #
        # THE PROCESS STARTS PAUSED, and only the whole chain plus one complete STORAGE/TAG/
        # STORAGELINK validation opens it. A stage that cannot establish its own precondition stops
        # the attempt — it does not log a warning and let the next stage decide the box's fate — so
        # the gate can never open on the strength of a catalog scan that succeeded after an earlier
        # prerequisite failed. While paused: database-dependent surfaces refuse, a new navigation
        # gets the local waiting page, the queue claims nothing, the scheduler is not started, and
        # the recovery coordinator — the ONLY component that contacts FileMaker while paused —
        # retries on a bounded cadence.
        try:
            from corpusfm.storage import get_backend
            from corpusfm.server import availability, catalog, queue_workers, scheduler, startup
            _be = get_backend()

            _resumed_once = {"warm": False}

            def _resume_database_work() -> None:
                """Make the steady state true. Runs on the closed→open edge, exactly once.

                Every callee is idempotent by its own guard (`start_synchronizer`,
                `scheduler.ensure_started` and `queue_workers.start_all` each hold one lock across
                their whole start), so a resume reached twice cannot fork the queue, leak a second
                synchronizer or start a second clock. On a LATER recovery this simply re-ensures the
                same three components are running.

                The ProjectionVersion / JOB-identity conversion gate is NOT asked here any more
                (packet 1361-01, round 3): it is a startup prerequisite, checked once, before the
                gate could open at all — so reaching this callback already means the corpus is one
                this build may address.
                """
                catalog.start_synchronizer(_be)
                scheduler.ensure_started()
                try:
                    from corpusfm.server import queue_handlers
                    queue_handlers.register_all()
                    queue_workers.start_all()
                except Exception:
                    logging.getLogger(__name__).error(
                        "queue workers could not be started after the database became available",
                        exc_info=True)
                try:
                    # Work check-ins whose Job run landed while no page or agent was connected, or
                    # whose comparison was interrupted by a restart (packet 1471). Off-thread: it
                    # reads storage and must not delay the open edge.
                    import threading as _t
                    from corpusfm.server.work.continuation import reconcile as _work_reconcile
                    _t.Thread(target=_work_reconcile, args=(_be,), name="cfm-work-reconcile",
                              daemon=True).start()
                except Exception:
                    logging.getLogger(__name__).warning("Work reconciliation could not start",
                                                        exc_info=True)
                # ── warmups, on the SUCCESSFUL STARTUP EDGE, once per process ──────────────
                # Both used to be unconditional boot daemon threads. Neither is a prerequisite —
                # one reads the vector index, the other the published installation state — but both
                # run work that presupposes a serving box, and starting them on a PAUSED process
                # meant a box that never opened still paid for them. They are here, once, behind a
                # flag: a later recovery re-ensures the components above and does not re-warm.
                if _resumed_once["warm"]:
                    return
                _resumed_once["warm"] = True
                try:
                    import threading as _t

                    def _prewarm_index() -> None:
                        # Search-index format upgrade (packet 1478): remove an ACTUALLY incompatible
                        # index through its own supported reset BEFORE the membership warmup reads
                        # it. Never enqueues; re-indexing is the user's explicit toast action.
                        from corpusfm.server import index_upgrade
                        index_upgrade.reconcile_at_startup(_be)
                        # Loads ONE config of its own: this is a once-per-process warmup on the
                        # startup edge, not a request, and no request-scoped config exists yet. The
                        # strict scan: requests only read what a background read like this publishes.
                        from corpusfm.app.app_config import load_app_config
                        from corpusfm.app.web.routes.api.library import _indexed_uuids
                        _indexed_uuids(load_app_config())

                    _t.Thread(target=_prewarm_index, name="cfm-index-prewarm",
                              daemon=True).start()
                except Exception:
                    logging.getLogger(__name__).debug("index-cache prewarm skipped", exc_info=True)
                try:
                    import threading as _t

                    def _diagnose():
                        try:
                            from corpusfm.server import readiness
                            readiness.invalidate()
                            readiness.report(force=True)
                        except Exception:
                            logging.getLogger(__name__).debug("readiness warm skipped",
                                                              exc_info=True)
                    _t.Thread(target=_diagnose, name="cfm-readiness", daemon=True).start()
                except Exception:
                    logging.getLogger(__name__).debug("readiness warm thread skipped",
                                                      exc_info=True)

            # REGISTER, THEN START THE ONE COORDINATOR (packet 1361-01, round 7). Registering
            # first puts the resume callback in place before the coordinator's first attempt can
            # open the gate. `startup.recover` is what keeps boot conversions once-per-process:
            # before startup completes it runs the whole chain, after it completes it runs a
            # complete catalog validation and nothing else.
            #
            # THE LIFESPAN RUNS NO ATTEMPT OF ITS OWN. Initialization is the coordinator's first
            # action, on its own thread, beginning immediately — so there is exactly one thread that
            # ever performs a startup or recovery attempt, and no arrangement in which two overlap.
            # This listener starts serving while the process is still PAUSED, which is the point:
            # the supervisory surface (static assets, the local probe, the waiting page) is up and
            # explaining itself from the first request, and every functional surface refuses until
            # initialization succeeds.
            # Membership prewarm (packet 1478): ARMED here with the retained backend, started by
            # the first authenticated page entry — never by startup itself.
            try:
                from corpusfm.app.web import index_prewarm
                index_prewarm.arm(_be)
            except Exception:
                logging.getLogger(__name__).debug("index prewarm not armed", exc_info=True)
            availability.supervise(_be, resume=_resume_database_work, recover=startup.recover)
            availability.start_coordinator()
            # Search-index cleanup: first pass six hours after THIS startup, then every six hours.
            # Each pass checks readiness itself, so a paused box only skips a grid point.
            try:
                from corpusfm.server import index_cleanup
                index_cleanup.start(_be)
            except Exception:
                logging.getLogger(__name__).warning("search index cleanup clock not started",
                                                    exc_info=True)
        except Exception:
            logging.getLogger(__name__).error("startup readiness could not be attempted",
                                              exc_info=True)
        # Scheduled refusal-only update observation (packet 1281): ONE box-wide clock so the
        # passive browser polls (packet 1251, D2) have fresh refs to classify. Starts only on a
        # published installation — start_if_published gates on app_paths.is_published() itself,
        # because update_service.check()'s development route fetches directly. Never fails startup.
        _update_observer = None
        try:
            from corpusfm.server.update_observer import start_if_published
            _update_observer = start_if_published()
        except Exception:
            logging.getLogger(__name__).debug("scheduled update observation skipped", exc_info=True)
        # System Stats (packet 1409): the one per-process collector. Never fails startup.
        from corpusfm.server import metrics as _metrics
        _metrics.start()
        # The mounted MCP app runs its OWN lifespan (the streamable-HTTP session manager); enter
        # it within ours, or its task group is never initialized ("Task group is not initialized").
        try:
            if mcp_app is not None:
                async with mcp_app.lifespan(app):
                    yield
            else:
                yield
        finally:
            # uvicorn has already waited its bounded connection grace and cancelled what remained;
            # anything still listed here did not unwind on cancellation.
            try:
                from corpusfm.app.web.inflight import log_open_requests
                log_open_requests("lifespan shutdown")
            except Exception:
                pass
            # Refuse new generations the moment shutdown begins; the running ones are drained last,
            # against a grace counted from here (packet 1432).
            try:
                from corpusfm.app.web.routes.api.generate import stop_accepting
                stop_accepting()
            except Exception:
                pass
            # Shutdown prevents any LATER cycle; it does not join an observation already handed to
            # the privileged one-shot (packet 1281 route step 6).
            if _update_observer is not None:
                _update_observer.stop()
            try:
                from corpusfm.server import index_cleanup
                index_cleanup.stop()
            except Exception:
                pass
            _metrics.stop()          # completed minutes only; never delays stop
            try:
                from corpusfm.server import availability, catalog, queue_workers, scheduler
                # The coordinator FIRST: it is the only thing that may still be contacting
                # FileMaker, and it is stopped and JOINED wherever it is — mid-attempt, sleeping
                # between retries, or dormant. Both of its events are set, so a dormant wait with no
                # timeout returns immediately (round 7).
                availability.stop_coordinator()
                try:
                    from corpusfm.app.web import index_prewarm
                    index_prewarm.stop()     # signal + bounded join; a stopped worker never publishes
                except Exception:
                    pass
                catalog.stop_synchronizer()
                scheduler.stop_scheduler()   # signal + join the web-owned scheduler clock
                # After the scheduler (its pokes can no longer respawn anything) and before the gate
                # resets: discovery, watchdog and idle workers are joined before the host lock goes.
                queue_workers.stop_all()
                availability.reset()         # clear the gate with the process
            except Exception:
                pass
            try:
                from corpusfm.app.web.routes.api.generate import shutdown_pool
                shutdown_pool()
            except Exception:
                logging.getLogger(__name__).warning("generation pool shutdown failed", exc_info=True)
    return _lifespan


_GATE_ALLOW = (
    "/needs-upgrade", "/static", "/login", "/logout", "/favicon",
    "/auth/oidc",   # SSO login/callback establish the session — reachable like /login (packet 1065)
    # Reachable while a blob-encryption conversion holds the global lock:
    "/converting", "/api/settings/storage/blob-encryption/status",
    # The folded-in MCP — gated by fastmcp's own bearer token, not the web session/redirects:
    "/mcp",
    # NOTE: the RFC 9728 protected-resource metadata path (packet 1175) is deliberately NOT here — a
    # startswith() prefix entry would also exempt neighbors/descendants. It is exempted by EXACT match
    # in _deployment_gate, from the actual registered route paths (see create_app).
)


def create_app() -> FastAPI:
    from corpusfm.app.web.deployment import is_migrated

    # ZERO CONFIG, AND EARLY ENOUGH TO MATTER: a box that has not been told its own external address
    # takes one it detects (packet 1219 ruling) — and it must do so BEFORE the MCP application is
    # constructed, because building it imports `corpusfm.mcp.server`, which resolves the address it
    # will advertise ONCE, at module scope (`SERVING_BASE`). Packet 1219 moved this out of the first
    # request and into the lifespan for exactly that reason; the lifespan still runs AFTER this line,
    # so a first boot asserted the address and then served discovery-less MCP until someone restarted
    # the service. Measured on a fresh Linux install (packet 1250): the address never arrived at all
    # because of the compose defect, so this half was never exercised.
    #
    # Synchronous and ahead of the mount, so a fresh published installation serves OAuth discovery on
    # its FIRST boot with no operator input. Never fails app construction: a box with no usable
    # address is a supported state (bearer MCP still works), which is what the resolver reports.
    try:
        from corpusfm.app.web.deployment import assert_external_base_at_startup
        assert_external_base_at_startup()
    except Exception:
        import logging
        logging.getLogger(__name__).debug("startup address assertion skipped", exc_info=True)

    # The status belongs to the application about to be composed, so any record left by a PREVIOUS
    # composition in this process is cleared first and the fresh one is hung on the app itself. One
    # process composes one app in production; a test session composes many, and a module-global that
    # outlived its app reported another application's mount (caught by test_mcp_info_route in a full
    # run, passing in isolation — the order-dependent shape this repo treats as a hidden guard).
    from corpusfm.server import mcp_status as _mcp_status

    _mcp_status.begin_composition()
    mcp_app = _build_mcp_app()
    application = FastAPI(
        title="CORPUSfm", docs_url=None, redoc_url=None, lifespan=_make_lifespan(mcp_app)
    )

    application.state.mcp_runtime = _mcp_status.runtime_status()

    # The composition edge (packet 006): build the runtime graph ONCE here and hang it on
    # app.state. Surfaces read it via the get_ctx dependency instead of importing the resolvers
    # ad hoc. Transitional facade — behaviour-identical to the current per-call discovery.
    from corpusfm.runtime import build_context
    application.state.ctx = build_context()

    application.add_middleware(
        SessionMiddleware,
        secret_key=session_secret(),
        session_cookie="corpusfm_session",
        same_site="lax",
        max_age=SESSION_IDLE_TIMEOUT,  # 12h idle window; slides on activity, capped absolutely (packet 1030)
        # Secure cookie once served over HTTPS via the FMS reverse proxy. Off at root /
        # un-migrated (plain HTTP) so the cookie still works there. Evaluated at startup.
        https_only=is_migrated(),
    )

    # Host allow-list (defence against Host-header spoofing / cache poisoning). CONFIG-DRIVEN so it
    # can never lock out a box by guessing the wrong public hostname: only active when
    # CORPUSFM_ALLOWED_HOSTS is set (comma-separated, e.g. "fms-host.example.com"); loopback is
    # always allowed so the box's own health checks + the deploy smoke test work. Unset → not added
    # (nginx already fronts the only public path). The installer can set it to the FMS hostname.
    import os as _os
    _hosts = [h.strip() for h in _os.environ.get("CORPUSFM_ALLOWED_HOSTS", "").split(",") if h.strip()]
    if _hosts:
        for _h in ("localhost", "127.0.0.1"):
            if _h not in _hosts:
                _hosts.append(_h)
        application.add_middleware(TrustedHostMiddleware, allowed_hosts=_hosts)

    # ── CSRF (double-submit cookie) ──────────────────────────────────────────────
    # SameSite=Lax on the session cookie already blocks cross-site cookie-bearing POSTs; this is the
    # belt-and-suspenders. A readable `corpusfm_csrf` cookie is issued on responses; the SPA's global
    # fetch wrapper echoes it as an X-CSRF-Token header on same-origin mutating requests, and we
    # require the two to match. ONLY cookie-authenticated browser requests are checked — Bearer
    # (MCP / upload token) is token-auth, the /login POST establishes the session, and the /mcp mount
    # has its own bearer gate; all exempt. Inert outside server mode (the dev/test path).
    from corpusfm.config import is_server_mode as _is_server_mode
    _CSRF_EXEMPT = ("/login", "/logout", "/mcp", "/static", "/favicon")
    # EXACT-match exemptions (packet 1179 review §5): ONLY the server-rendered consent FORM POST is
    # exempt from the SPA double-submit HEADER check (it has no fetch wrapper to echo the header); it
    # carries its OWN mandatory, single-use, session-bound synchronizer CSRF token instead
    # (routes/oauth.py). Any OTHER mutating /oauth/* path (a neighbour, a future route) is NOT exempt and
    # still receives the global double-submit protection.
    _CSRF_EXEMPT_EXACT = frozenset({"/oauth/consent"})
    # Cookie-security is FROZEN at boot (packet 073-A, decision a): migration REQUIRES A RESTART.
    # https_only / _csrf_secure are set here from is_migrated() and never recomputed per-request, so
    # a mid-migration flip (which the per-request _deployment_gate would see) can't leave the two
    # disagreeing — the operator restarts as part of migrating. Do NOT move these to per-request.
    _csrf_secure = is_migrated()

    @application.middleware("http")
    async def _csrf(request, call_next):
        import hmac as _hmac
        import secrets as _secrets
        from starlette.responses import JSONResponse as _JSON
        if _is_server_mode() and request.method not in ("GET", "HEAD", "OPTIONS", "TRACE"):
            # Use the ROOT-PATH-STRIPPED route, not request.url.path: behind the FMS proxy with
            # --root-path /corpusfm the raw path is "/corpusfm/login", which fails to match the
            # exempt "/login" prefix → the login POST was wrongly CSRF-checked and 403'd remotely
            # (it worked on loopback, where there's no prefix). route_path() normalizes both.
            from corpusfm.app.web.deployment import route_path
            path = route_path(request)
            bearer = request.headers.get("authorization", "").startswith("Bearer ")
            exempt = bearer or (path in _CSRF_EXEMPT_EXACT) or any(path.startswith(p) for p in _CSRF_EXEMPT)
            # Packet 073-A: require the double-submit token for EVERY mutating, non-exempt, non-bearer
            # request — NOT only when a session cookie is present. The old cookie-presence gate meant
            # that on a migrated box reached over plain HTTP (Secure cookie dropped) the CSRF check
            # evaporated along with auth; enforcement must not depend on the cookie surviving. A
            # request without a session is unauthenticated anyway (require_auth 401s it) — failing it
            # closed here is strictly safer. Browsers always carry the readable corpusfm_csrf cookie
            # (set on every response) + echo it as X-CSRF-Token; token auth uses the exempt Bearer path.
            if not exempt:
                ck = request.cookies.get("corpusfm_csrf", "")
                hd = request.headers.get("x-csrf-token", "")
                if not ck or not hd or not _hmac.compare_digest(ck, hd):
                    return _JSON({"detail": "CSRF token missing or invalid"}, status_code=403)
        resp = await call_next(request)
        if "corpusfm_csrf" not in request.cookies:
            resp.set_cookie("corpusfm_csrf", _secrets.token_urlsafe(32),
                            samesite="lax", secure=_csrf_secure, httponly=False, path="/")
        return resp

    @application.middleware("http")
    async def _security_headers(request, call_next):
        # Baseline browser-side hardening on every response. Deliberately NO restrictive
        # script-src/style-src CSP: the app runs Alpine (eval-based) and serves self-contained
        # Explorer/Diff HTML previews with inline scripts/styles — a strict CSP would break them.
        # We DO set frame-ancestors (clickjacking), nosniff (MIME confusion), and a referrer policy.
        resp = await call_next(request)
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault(
            "Content-Security-Policy", "frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
        return resp

    application.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    _well_known_exact: set = set()
    if mcp_app is not None:
        application.mount("/mcp", mcp_app)
        # `/mcp` answers DIRECTLY (packet 1329). Starlette's Mount 307s the no-slash form to `/mcp/`;
        # the canonical address we publish is now the no-slash one, and a client that POSTs to it should
        # not depend on following a redirect. `/mcp/` is unchanged.
        application.add_middleware(_ExactMcpPathIsNotARedirect)
        # RFC 9728 discovery (packet 1175): serve the protected-resource metadata at the HOST ROOT
        # (/.well-known/oauth-protected-resource/corpusfm/mcp), where the 401 WWW-Authenticate
        # challenge points. The mounted /mcp app's own copy lives under the prefix and is unreachable
        # there; these top-level routes are what the FMS-safe host-root proxy rule forwards. Empty
        # (no-op) when MCP auth is not configured OR discovery is disabled (no canonical base).
        from corpusfm.mcp.server import resource_metadata_routes, authorization_server_metadata_routes
        # Packet 1175: RFC 9728 protected-resource metadata. Packet 1179: when browser OAuth is enabled,
        # ALSO the RFC 8414 authorization-server metadata (both at the host root; the AS list is [] when
        # OAuth is off, so this is a no-op on a default install).
        _wk_routes = list(resource_metadata_routes()) + list(authorization_server_metadata_routes())
        application.router.routes.extend(_wk_routes)
        # Exact paths (canonical + no-slash alias) for the deployment-gate exemption below — an exact
        # set, never a prefix, so a neighbor (.../mcpX) or descendant (.../mcp/evil) is NOT exempted.
        _well_known_exact = {getattr(r, "path", "") for r in _wk_routes if getattr(r, "path", "")}

    @application.middleware("http")
    async def _deployment_gate(request, call_next):
        # ONE lock, fail-open (never break a working box): a server install that is not behind the
        # FMS reverse proxy yet → /needs-upgrade. We support only the co-located proxy deployment,
        # so an un-migrated server box is directed to run the installer rather than running a second
        # (direct/root) version.
        #
        # The DB-schema lock that used to live here is RETIRED (packet 1361-01, round 12). It
        # redirected a SERVING box to `/build-mismatch`, and a box with a proven mismatch is not
        # serving: round 11 made it a deterministic startup refusal, so the process pauses before
        # this middleware can be reached and the paused supervisory page owns the guidance.
        try:
            from corpusfm.app.web.deployment import route_path, prefixed, needs_proxy_migration
            path = route_path(request)   # root_path-stripped, so allowlist matches behind the proxy
            # Prefix allow-list for app surfaces + an EXACT-match set for the RFC 9728 metadata path
            # (packet 1175) so only the canonical path + its trailing-slash alias are exempt — never a
            # neighbor or descendant.
            allowed = (path in _well_known_exact) or any(path.startswith(p) for p in _GATE_ALLOW)
            if not allowed:
                from starlette.responses import RedirectResponse
                from corpusfm.app.web import blob_conversion
                # A bulk blob re-encode holds a global lock — everyone waits at /converting.
                if blob_conversion.is_running():
                    return RedirectResponse(prefixed(request, "/converting"), status_code=302)
                if needs_proxy_migration():
                    return RedirectResponse(prefixed(request, "/needs-upgrade"), status_code=302)
        except Exception:
            pass
        return await call_next(request)

    # ── THE PAUSE BOUNDARY (packet 1361-01, round 3) ─────────────────────────────────────────────
    #
    # DECLARED LAST ON PURPOSE, which in Starlette makes it the OUTERMOST http middleware. A paused
    # CORPUSfm must reach no database at all, and everything inside this one does: the routes below
    # resolve a session user, team settings, preferences and AI configuration before rendering a
    # single page. Putting the boundary outside them is what makes "no database operation while
    # paused" a property of the process rather than a claim about each endpoint.
    #
    # THREE OUTCOMES, and nothing else:
    #
    # 1. **Reachable while paused** — static assets and ONE local liveness fact. Nothing else. They
    #    are what lets a browser paint something and learn when the box is back.
    # 2. **`/api` refuses with the SAME body every banner already reads** — `catalog_failed` /
    #    `unavailable` / `reason`, at 200 so an already-loaded page renders its existing freeze
    #    instead of a generic network error. `/api/status/notifications` is NOT exempt any more: it
    #    read JOB and ALERT on a repeating poll from every open tab, and its `except` swallowed the
    #    failure into a zeroed result that
    #    looked like real news.
    # 3. **A NEW navigation gets one local waiting page** — no authentication, no USER, SETTINGS,
    #    AI, preference or any other lookup, and no application shell. Login and the OAuth
    #    application flow are deliberately in this class: they wait for recovery rather than probing
    #    FileMaker for an account or a registration.
    #
    # `/mcp` passes through to the mounted MCP application, which enforces the same pause in its own
    # middleware with the tool vocabulary its clients read.
    _PAUSE_PASS_PREFIXES = ("/static", "/favicon")
    # The RFC 9728 / RFC 8414 discovery documents, by EXACT registered path — the same discipline the
    # deployment gate uses, so a neighbour or descendant is never exempted. They are composed at
    # startup from module state and read nothing at request time, and an MCP client fetches them
    # before it can reach anything the pause would refuse; withholding them turns "the database is
    # paused" into an opaque discovery failure.
    _PAUSE_PASS_EXACT = frozenset(_well_known_exact)
    _LIVENESS_PATH = "/api/health"
    _MCP_PREFIX = "/mcp"

    @application.middleware("http")
    async def _database_readiness(request, call_next):
        from corpusfm.server import availability
        if availability.is_open():
            return await call_next(request)
        from starlette.responses import JSONResponse as _JSON
        from corpusfm.app.web.deployment import route_path, prefixed
        path = route_path(request)
        if path == _LIVENESS_PATH:
            # ANSWERED HERE, not passed through. While paused this is the one fact the waiting page
            # below polls to know when to reload, and it must not depend on any inner middleware: the
            # deployment gate sits inside this one and redirects an un-migrated box's every
            # non-allowlisted path to `/needs-upgrade`, which would leave the page polling an HTML
            # redirect forever. It is a process-state read and nothing else.
            # `phase` is the DIAGNOSTIC reason within the single PAUSED state (round 7) — what the
            # waiting page renders. It is not a readiness state: `database_ready` is the only fact
            # anything branches on, and it is False for all three phases.
            resp = _JSON({"ok": True, "database_ready": False,
                          "state": "paused", "phase": availability.phase()})
            resp.headers["Cache-Control"] = "no-store"
            return resp
        if (path in _PAUSE_PASS_EXACT
                or path.startswith(_PAUSE_PASS_PREFIXES)
                or path == _MCP_PREFIX or path.startswith(_MCP_PREFIX + "/")):
            return await call_next(request)
        payload = dict(availability.unavailable_payload())
        payload["detail"] = availability.unavailable_message()
        wants_html = (path[:4] != "/api"
                      and "text/html" in (request.headers.get("accept") or ""))
        if wants_html:
            from starlette.responses import HTMLResponse
            from corpusfm.app.web._paused_page import paused_page_html
            # `detail` is the startup chain's own guidance sentence, already composed from facts
            # a successful probe read; the page escapes it and only the build-mismatch copy uses it.
            resp = HTMLResponse(paused_page_html(prefixed(request, "/api/health"),
                                                 availability.phase(), availability.detail()))
        else:
            # 200, not 503: every existing consumer of this shape — the artifacts list, the picker,
            # the tag page, the ISV strip — reads `catalog_failed`/`unavailable` off a parsed body
            # and freezes on it. A status change would turn a rendered explanation into a generic
            # network error, which is the opposite of the ruling. It also keeps a reverse proxy from
            # substituting its own error page for the one we wrote.
            resp = _JSON(payload)
        resp.headers["Cache-Control"] = "no-store"
        # The security headers are normally added by an INNER middleware this response never
        # reaches, so they are set here rather than lost.
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault(
            "Content-Security-Policy", "frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
        return resp

    application.include_router(pages_router)
    application.include_router(oauth_router)   # packet 1179 — browser OAuth authorize + consent
    application.include_router(api_router, prefix="/api")

    # Outermost, so it sees every request including the mounted MCP app.
    from corpusfm.app.web.inflight import InflightRequests
    application.add_middleware(InflightRequests)

    _require_session_middleware(application)
    return application


def _require_session_middleware(application) -> None:
    """Fail-loud invariant (packet 073-B): auth + every gate rely on SessionMiddleware populating
    request.scope["session"]; the gate deps SOFT-PASS when it's absent (deliberate for bare test
    apps). If enforcement is on (server mode) but the middleware is somehow not installed — a future
    refactor removing/misordering it — gates would silently open. Assert at boot instead, so that
    mistake dies here rather than shipping a wide-open app."""
    from corpusfm.config import is_server_mode
    if is_server_mode() and not any(
        m.cls is SessionMiddleware for m in application.user_middleware
    ):
        raise AssertionError(
            "SessionMiddleware must be installed in server mode — auth and all gates depend on it; "
            "without it every gate soft-passes (fail-open)."
        )


app = create_app()
