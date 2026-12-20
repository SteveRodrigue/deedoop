"""``python -m deedoop`` starts the web UI and the background worker.

``deedoop reset-password`` sets a new admin password from the server's console
(``docker exec -it deedoop deedoop reset-password``) and signs out every browser.
Only someone with a shell on the server can run it, which is the right bar.
"""

from __future__ import annotations

import argparse
import getpass
import logging
import os
import sys

from .config import load


def _remove_ram_leftover(db_path) -> None:
    """0.42 could keep the index in RAM (removed: copying it there and saving
    it back took most of the memory of a 12 GB server and brought it down).
    A save cut short left ``deedoop.db.saving`` next to the index: as big as
    the index and never read. The index itself was only replaced once a save
    was whole, so it needs nothing."""
    from pathlib import Path

    left = Path(str(db_path) + ".saving")
    try:
        if left.is_file():
            left.unlink()
            logging.getLogger("deedoop.startup").warning("Removed %s, left by an unfinished save from RAM", left)
    except OSError as e:
        logging.getLogger("deedoop.startup").warning("Could not remove %s: %s", left, e)


def _load_index_pace(db_path) -> None:
    """Load the saved busy target before db.init() so startup upgrades obey it."""
    from . import db, indexpace

    if not db.web_path(db_path).exists():
        return
    wconn = db.connect_web(db_path)
    try:
        indexpace.set_target(db.get_settings(wconn)["busy_target_pct"])
    finally:
        wconn.close()


def serve() -> None:
    import uvicorn

    from . import applog, tls
    from .tls_port import sniffing_protocol

    applog.install()  # the Log page's "deedoop itself": from the first line on
    from .web.app import create_app
    from .web.startup import StartupGate
    from .worker import Worker

    cfg = load()
    os.environ.setdefault("SQLITE_TMPDIR", str(cfg.config_dir))
    _remove_ram_leftover(cfg.db_path)
    info = tls.prepare(cfg)
    extra = {}
    if info.enabled:
        # SC8: TLS 1.2+ with forward-secret AEAD ciphers (tls.server_context). The port
        # also answers plain http:// with a redirect, for Unraid's WebUI link (tls_port.py).
        extra = {"http": sniffing_protocol(tls.server_context(info.cert_path, info.key_path))}
        logging.getLogger("deedoop.tls").info(
            "HTTPS on with %s certificate, SHA-256 fingerprint %s",
            "your" if info.source == "yours" else "a self-signed", info.fingerprint)
        for p in info.problems:
            logging.getLogger("deedoop.tls").warning("%s", p)
    worker = Worker(cfg, isolate=True)

    def prepare():
        # Opening and upgrading the database can take minutes after an update: the
        # gate answers with a waiting page meanwhile (web/startup.py).
        _load_index_pace(cfg.db_path)
        app = create_app(cfg, worker=worker, start_worker=False, tls_info=info)
        worker.start()
        logging.getLogger("deedoop.startup").info("Ready")
        return app

    # Docker kills the container 10 s after asking it to stop: pages still loading
    # get 5 s, so the worker always gets to record a clean stop (restarts.py).
    uvicorn.run(StartupGate(prepare, shutdown=worker.shutdown), host=cfg.host, port=cfg.port, log_level="info",
                access_log=False, server_header=False, timeout_graceful_shutdown=5, **extra)


def healthcheck() -> int:
    """For Docker's HEALTHCHECK: 0 when the web UI answers, over HTTP or HTTPS."""
    import ssl
    import urllib.request

    cfg = load()
    scheme = "https" if cfg.https else "http"
    ctx = None
    if cfg.https:
        # Our own certificate on 127.0.0.1, possibly self-signed: only that the server answers matters here.
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    try:
        with urllib.request.urlopen(f"{scheme}://127.0.0.1:{cfg.port}/healthz", timeout=4, context=ctx) as r:  # noqa: S310 - fixed local URL
            return 0 if r.status == 200 else 1
    except OSError:
        return 1


def reset_password(stdin: bool = False) -> int:
    from . import auth, db

    cfg = load()
    db.init(cfg.db_path)
    conn = db.connect(cfg.db_path)
    try:
        if stdin:
            password = sys.stdin.readline().rstrip("\n")
        else:
            password = getpass.getpass("New admin password: ")
            if getpass.getpass("Again: ") != password:
                print("The two passwords are different.", file=sys.stderr)
                return 1
        user = auth.the_admin(conn)
        try:
            if user is None:
                uid = auth.create_admin(conn, "admin", password)
                name = "admin"
            else:
                uid, name = user["id"], user["username"]
                auth.set_password(conn, uid, password)
        except auth.AuthError as e:
            print(e, file=sys.stderr)
            return 1
        db.web(conn).execute("DELETE FROM lockouts")
        auth.event(conn, "password_reset", name, "console", "from the command line; all sessions ended")
        print(f"Password set for {name}. Every browser was signed out.")
        return 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="deedoop", description="deedoop: dedupe your hoard, safely.")
    sub = p.add_subparsers(dest="cmd")
    sub.add_parser("serve", help="start the web UI (the default)")
    sub.add_parser("healthcheck", help="exit 0 if the web UI answers (for Docker)")
    rp = sub.add_parser("reset-password", help="set a new admin password and sign out every browser")
    rp.add_argument("--stdin", action="store_true", help="read the password from standard input")
    args = p.parse_args(argv)
    if args.cmd == "reset-password":
        sys.exit(reset_password(args.stdin))
    if args.cmd == "healthcheck":
        sys.exit(healthcheck())
    serve()


if __name__ == "__main__":
    main()
