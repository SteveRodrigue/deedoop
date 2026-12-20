"""Read-only thumbnail, media streaming, and video poster routes."""

from __future__ import annotations

import os
from pathlib import Path

import anyio.to_thread
from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, Response
from starlette.concurrency import run_in_threadpool

from ... import av, queries, safepath
from ...imaging import THUMB_EXTS
from ..context import PLACEHOLDER_SVG, AppContext, StillFailed, _stream_open_file, _used


def _cached_thumb(dest: Path) -> bool:
    if dest.exists():
        _used(dest)
        return True
    return False


def router(ctx: AppContext) -> APIRouter:
    r = APIRouter()

    @r.get("/thumb/{file_id}")
    async def thumb(request: Request, file_id: int, s: int = 320):
        # Async only to wait for a slot without a thread: every file and
        # database read runs in a thread (deedoop-event-loop: never SQLite here).
        size = 160 if s <= 160 else 320 if s <= 320 else 640
        row = await run_in_threadpool(ctx.thumb_row, file_id)
        if row is None or (row["ext"] not in THUMB_EXTS and row["ext"] not in av.VIDEO_EXTS):
            return Response(status_code=404)
        if not queries.can_thumb(row):
            return Response(PLACEHOLDER_SVG, media_type="image/svg+xml", headers={"Cache-Control": "max-age=300"})
        dest = ctx.cfg.thumbs_dir / str(size) / f"{file_id % 256:02x}" / f"{file_id}-{row['mtime_ns']}-{row['size']}.jpg"
        if not await run_in_threadpool(_cached_thumb, dest):
            async with ctx.thumb_slots:
                if await request.is_disconnected():
                    return Response(status_code=204)  # the page was left: nobody waits for it
                answer = await anyio.to_thread.run_sync(ctx.make_thumb, file_id, row, dest, size)
            if answer is not None:
                return answer
        return FileResponse(dest, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})

    @r.get("/media/{file_id}")
    def media_file(request: Request, file_id: int):
        """Play a song or video in the file page. Read-only, loose files only,
        audio and video types only, served with range requests (SC1: a GET
        that reads, never writes)."""
        c = ctx.conn()
        try:
            row = c.execute("SELECT f.dir, f.name, f.ext, f.size, f.mtime_ns, f.container_id, f.state, r.path "
                            "FROM files f JOIN roots r ON r.id = f.root_id WHERE f.id = ? AND r.enabled = 1",
                            (file_id,)).fetchone()
        finally:
            c.close()
        if row is None or row["container_id"] or row["state"] != "present" or row["ext"] not in av.PLAYABLE:
            return Response(status_code=404)
        path = Path(row["path"]) / row["dir"] / row["name"]
        if not safepath.inside(str(path), str(ctx.cfg.mnt)):
            return Response(status_code=404)
        try:
            f = safepath.open_read(str(path))
        except OSError:
            return Response(status_code=404)
        try:
            st = os.fstat(f.fileno())
            if (st.st_size, st.st_mtime_ns) != (row["size"], row["mtime_ns"]):
                f.close()
                return Response(status_code=404)
        except BaseException:
            f.close()
            raise
        return _stream_open_file(f, st.st_size, request, av.PLAYABLE[row["ext"]],
                                 {"Cache-Control": "private, max-age=3600"})

    @r.get("/poster/{file_id}")
    def poster(file_id: int):
        """A frame from the middle of a video, for the review queue (milestone 8)
        and the players' poster. Read-only; made once with ffmpeg and cached like
        thumbnails (SC1, SC3)."""
        try:
            dest = ctx.video_still(file_id)
        except (OSError, StillFailed):
            return Response(PLACEHOLDER_SVG, media_type="image/svg+xml", headers={"Cache-Control": "max-age=300"})
        if dest is None:
            return Response(status_code=404)
        return FileResponse(dest, media_type="image/jpeg", headers={"Cache-Control": "max-age=86400"})

    return r
