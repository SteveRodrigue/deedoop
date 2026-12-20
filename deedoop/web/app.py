"""FastAPI web UI. Server-rendered Jinja pages with htmx for live updates.

The UI never reads or writes the user's files. It reads the index, queues
jobs for the worker and changes settings.
"""

from __future__ import annotations

import threading
import warnings
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.routing import APIRoute
from fastapi.staticfiles import StaticFiles

from .. import __version__, applog, auth, av, db, indexpace, resources
from .. import summaries as summaries_mod
from ..config import AppConfig
from ..config import load as load_config
from ..imaging import make_thumbnail  # noqa: F401 - re-exported for test monkeypatching
from ..tls import TlsInfo
from ..worker import Worker
from . import security
from .context import (  # noqa: F401 - re-exported for tests and backwards compatibility
    APP_LOG,
    HERE,
    LOG_PAGE_LINES,
    PLACEHOLDER_SVG,
    PLAN_LIMIT,
    PREVIEW_MARKS,
    UNRAID_FILES,
    AppContext,
    MinMb,
    Page,
    Short,
    StillFailed,
    _iter_fd,
    _lines,
    _open_regular,
    _parse_single_range,
    _q,
    _q_params,
    _stream_open_file,
    _used,
    _with_msg,
    fmt_count,
    fmt_duration,
    fmt_time,
    tail_path,
    threshold_of,
)
from .routes import ROUTERS


def create_app(cfg: AppConfig | None = None, worker: Worker | None = None, start_worker: bool = True,
               tls_info: TlsInfo | None = None) -> FastAPI:
    cfg = cfg or load_config()
    applog.install()  # the "deedoop itself" log, from the database upgrade on
    if db.web_path(cfg.db_path).exists():
        wconn = db.connect_web(cfg.db_path)
        try:
            indexpace.set_target(db.get_settings(wconn)["busy_target_pct"])
        finally:
            wconn.close()
    db.init(cfg.db_path)
    # Thumbnails of photos with damaged EXIF made Pillow print warnings with no file
    # name into the container log; scans record them, with the path, in the scan log.
    warnings.filterwarnings("ignore", category=UserWarning, module=r"PIL\.")
    worker = worker or Worker(cfg, isolate=True)  # jobs in their own process: pages stay quick

    # Pages reuse their database connections (db.Pool): opening one per request
    # waited on the disk again and again while a scan kept it busy.
    pool = db.Pool(cfg.db_path)
    network = security.Network(cfg.trusted_proxies)
    # Which media tools work is asked once, now, in the background: the first
    # page after a start ran ffmpeg itself, slow while a scan keeps the disk busy.
    threading.Thread(target=av.chromaprint_available, name="probe-tools", daemon=True).start()
    setup_code = auth.SetupCode()
    c0 = db.connect(cfg.db_path)
    try:
        indexpace.set_target(db.get_settings(c0)["busy_target_pct"])
        auth.bootstrap(c0, cfg.admin_password, setup_code)
    finally:
        c0.close()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if start_worker:
            worker.start()
        yield
        if start_worker:
            worker.shutdown()
        pool.close()

    guard = security.Guard(pool.get, network, worker.make_way)
    # Every route runs the guard first: sign-in, CSRF, origin and host checks (SC1).
    app = FastAPI(title="deedoop", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None, dependencies=[Depends(guard)])
    app.state.cfg = cfg
    app.state.worker = worker
    app.state.pool = pool
    app.state.close_pool = pool.close
    app.state.setup_code = setup_code
    app.add_middleware(security.SecurityHeaders, csp=security.content_security_policy(
        security.inline_script_hashes(HERE / "templates" / "base.html")))
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    # The Organize preview is built in the background (summaries.py). It shows
    # files and their places, which only a scan or a change job moves: other
    # POSTs (marks, Review, settings) and a job still running never rebuild it.
    sums = summaries_mod.Summaries(cfg.db_path, running_every=None, job_types=("scan", "action", "undo", "purge"))
    app.state.summaries = sums

    # The header's resource monitor reads /proc and the cgroup, never the index.
    app.state.monitor = resources.Monitor()

    ctx = AppContext(
        cfg=cfg,
        worker=worker,
        pool=pool,
        network=network,
        guard=guard,
        setup_code=setup_code,
        summaries=sums,
        tls_info=tls_info,
    )
    # Register each router's APIRoutes directly on app.router so app.routes
    # holds APIRoute objects (FastAPI 0.165+ include_router wraps them in
    # _IncludedRouter, which breaks tests that inspect app.routes directly).
    for build_router in ROUTERS:
        for route in build_router(ctx).routes:
            if isinstance(route, APIRoute):
                app.router.add_api_route(
                    route.path,
                    route.endpoint,
                    methods=route.methods,
                    response_class=route.response_class,
                    dependencies=route.dependencies,
                    name=route.name,
                    include_in_schema=route.include_in_schema,
                )

    return app
