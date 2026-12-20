"""Polls read nothing from the index unless the answer can have changed, and
stop while the tab is hidden (frugal rule in CLAUDE.md)."""

import re
import time

from deedoop import db
from deedoop.web.app import HERE
from tests.test_web import make_client


def test_the_log_poll_answers_204_when_nothing_is_new(unraid):
    with make_client(unraid) as client:
        c = db.connect(unraid.db_path)
        try:  # a job "running" in another process: the test's worker never picks it up
            jid = c.execute("INSERT INTO jobs(type, state, params, created_at, started_at) "
                            "VALUES ('scan', 'running', '{}', ?, ?)", (time.time(), time.time())).lastrowid
            db.add_log(c, jid, [(time.time(), "info", "first line")])
            last = c.execute("SELECT MAX(id) FROM scan_log WHERE job_id = ?", (jid,)).fetchone()[0]
        finally:
            c.close()
        page = client.get(f"/log?job={jid}&partial=1").text
        assert f"after={last}" in page and "first line" in page
        assert client.get(f"/log?job={jid}&partial=1&after={last}").status_code == 204
        c = db.connect(unraid.db_path)
        try:
            db.add_log(c, jid, [(time.time(), "info", "second line")])
        finally:
            c.close()
        assert "second line" in client.get(f"/log?job={jid}&partial=1&after={last}").text


def test_every_poll_stops_while_the_tab_is_hidden():
    js = (HERE / "static" / "app.js").read_text()
    paused = set(re.search(r"var POLLS = \[([^\]]*)\]", js).group(1).replace('"', "").replace(" ", "").split(","))
    polled = set()
    for t in (HERE / "templates").glob("*.html"):
        for m in re.finditer(r'id="([\w-]+)"[^>]*hx-trigger="[^"]*every ', t.read_text()):
            polled.add(m.group(1))
    assert polled and polled <= paused, polled - paused


def test_counts_status_is_paused_when_hidden():
    js = (HERE / "static" / "app.js").read_text()
    paused = set(re.search(r"var POLLS = \[([^\]]*)\]", js).group(1).replace('"', "").replace(" ", "").split(","))
    assert "counts-status" in paused


def test_login_does_not_render_jobbar_even_when_a_job_is_running(unraid):
    c = db.connect(unraid.db_path)
    try:
        c.execute("INSERT INTO jobs(type, state, params, created_at, started_at) "
                  "VALUES ('scan', 'running', '{}', ?, ?)", (time.time(), time.time()))
        c.commit()
    finally:
        c.close()
    with make_client(unraid, signed_in=False) as client:
        page = client.get("/login")
        assert page.status_code == 200
        assert 'id="jobbar"' not in page.text and "/partials/jobbar" not in page.text
