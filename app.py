"""FastAPI entrypoint — serves the PDF.js reader UI, SSE state stream, and TTS audio."""

import argparse
import asyncio
import json
import logging
import mimetypes
import os
import uuid

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from engines.edge_tts_engine import EdgeTTSEngine
from pdf.extractors.registry import EXTRACTORS
from playback.controller import PlaybackController
from utils.config import load_config

# Ensure Windows registry doesn't serve ESM .mjs files as text/plain
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("image/svg+xml", ".svg")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

_HERE = os.path.dirname(os.path.abspath(__file__))


def build_engine(config: dict):
    """Engine choice is read once from config.yaml at startup — no runtime switching."""
    name = config["tts"]["engine"]
    if name == "edge-tts":
        cfg = config["tts"]["edge-tts"]
        return EdgeTTSEngine(voice=cfg["voice"], rate=cfg["rate"], pitch=cfg["pitch"]), cfg["voice"], False
    if name == "kokoro":
        from engines.kokoro_engine import KokoroEngine

        cfg = config["tts"]["kokoro"]
        return KokoroEngine(voice=cfg["voice"], device=cfg["device"]), cfg["voice"], True
    if name == "xtts":
        from engines.xtts_engine import XTTSEngine

        cfg = config["tts"]["xtts"]
        return XTTSEngine(device=cfg["device"], speaker=cfg["speaker"]), cfg["speaker"], True
    raise ValueError(f"Unknown tts.engine in config.yaml: {name!r}")


class _TextRequest(BaseModel):
    text: str


class _ExtractorRequest(BaseModel):
    extractor: str


class _TransportRequest(BaseModel):
    action: str
    page: int | None = None


class _SeekRequest(BaseModel):
    page: int
    idx: int
    offset_ms: int = 0


class _SubpathPrefixMiddleware:
    """Allow deployment behind either prefix-stripping or prefix-preserving reverse proxies."""

    def __init__(self, app, prefix: str):
        self.app = app
        self.prefix = prefix.rstrip("/")

    async def __call__(self, scope, receive, send):
        if self.prefix and scope["type"] in ("http", "websocket"):
            path = scope.get("path", "")
            if path == self.prefix:
                scope = dict(scope, path="/")
            elif path.startswith(self.prefix + "/"):
                scope = dict(scope, path=path[len(self.prefix) :])
        await self.app(scope, receive, send)


def create_app(controller: PlaybackController, root_path: str = "") -> FastAPI:
    app = FastAPI(title="PDF Immersive Reading")
    base_prefix = root_path.rstrip("/")
    if base_prefix:
        app.add_middleware(_SubpathPrefixMiddleware, prefix=base_prefix)

    frontend_dir = os.path.join(_HERE, "frontend")
    uploads_dir = os.path.join(os.path.abspath(controller.cache_root), "_uploads")
    os.makedirs(uploads_dir, exist_ok=True)
    active_upload_path: dict[str, str | None] = {"path": None}

    with open(os.path.join(frontend_dir, "index.html"), encoding="utf-8") as f:
        index_template = f.read()
    index_html = index_template.replace("{{RD_BASE}}", base_prefix)

    app.mount("/static", StaticFiles(directory=frontend_dir), name="static")

    @app.get("/", response_class=HTMLResponse)
    def get_index():
        return HTMLResponse(index_html)

    @app.get("/logo.svg")
    def get_logo():
        return FileResponse(os.path.join(_HERE, "docs", "logo.svg"), media_type="image/svg+xml")

    @app.get("/api/info")
    def get_info():
        return {
            "engine": controller.engine_name,
            "voice": controller.voice,
            "extractor": controller.extractor_name,
            "extractors": list(EXTRACTORS.keys()),
        }

    @app.get("/api/document")
    def get_document():
        return JSONResponse(controller.document_manifest())

    @app.get("/api/pdf")
    def get_pdf():
        if not controller.pdf_path or not os.path.isfile(controller.pdf_path):
            raise HTTPException(status_code=404, detail="No PDF loaded")
        return FileResponse(controller.pdf_path, media_type="application/pdf")

    @app.get("/api/audio/{page}/{idx}")
    def get_audio(page: int, idx: int):
        ready = controller.get_ready(page, idx)
        if not ready or not os.path.isfile(ready.audio_path):
            raise HTTPException(status_code=404, detail="Audio not ready")
        return FileResponse(ready.audio_path, media_type="audio/mpeg")

    @app.post("/api/upload")
    async def upload_pdf(file: UploadFile = File(...), extractor: str | None = Form(None)):
        filename = file.filename or "document.pdf"
        if not filename.lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail="Only .pdf files are supported")

        dest = os.path.join(uploads_dir, f"{uuid.uuid4().hex}.pdf")
        with open(dest, "wb") as out:
            while chunk := await file.read(1024 * 1024):
                out.write(chunk)

        prev = active_upload_path["path"]
        active_upload_path["path"] = dest
        try:
            await run_in_threadpool(controller.load_pdf, dest, extractor)
        except Exception as exc:
            logger.exception("Failed to load uploaded PDF")
            raise HTTPException(status_code=400, detail=f"Failed to parse PDF: {exc}") from exc
        if prev and prev != dest and os.path.exists(prev):
            try:
                os.remove(prev)
            except OSError:
                pass
        return JSONResponse(controller.playback_snapshot())

    @app.post("/api/text")
    async def submit_text(body: _TextRequest):
        if not body.text or not body.text.strip():
            raise HTTPException(status_code=400, detail="Text cannot be empty")
        await run_in_threadpool(controller.load_text, body.text)
        return JSONResponse(controller.playback_snapshot())

    @app.post("/api/extractor")
    async def change_extractor(body: _ExtractorRequest):
        try:
            await run_in_threadpool(controller.reload_with_extractor, body.extractor)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse(controller.playback_snapshot())

    @app.post("/api/transport")
    def transport(body: _TransportRequest):
        action = body.action
        if action == "toggle":
            if controller.state == "PLAYING":
                controller.pause()
            else:
                controller.play()
        elif action == "play":
            controller.play()
        elif action == "pause":
            controller.pause()
        elif action == "next_sentence":
            controller.next_sentence()
        elif action == "prev_sentence":
            controller.prev_sentence()
        elif action == "next_page":
            controller.next_page()
        elif action == "prev_page":
            controller.prev_page()
        elif action == "goto_page" and body.page is not None:
            controller.goto_page(body.page)
        elif action == "ended":
            controller.sentence_audio_ended()
        else:
            raise HTTPException(status_code=400, detail=f"Unknown transport action: {action!r}")
        return JSONResponse(controller.playback_snapshot())

    @app.post("/api/seek")
    def seek(body: _SeekRequest):
        controller.seek_to_word(body.page, body.idx, body.offset_ms)
        return JSONResponse(controller.playback_snapshot())

    @app.get("/api/events")
    async def stream_events(request: Request):
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[None] = asyncio.Queue()

        def on_change():
            loop.call_soon_threadsafe(queue.put_nowait, None)

        unsubscribe = controller.subscribe(on_change)

        async def event_generator():
            try:
                yield f"data: {json.dumps(controller.playback_snapshot())}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        await asyncio.wait_for(queue.get(), timeout=15.0)
                        while not queue.empty():
                            queue.get_nowait()
                        yield f"data: {json.dumps(controller.playback_snapshot())}\n\n"
                    except TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                unsubscribe()

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    return app


def main():
    parser = argparse.ArgumentParser(description="Read a PDF aloud with live on-PDF highlighting.")
    parser.add_argument("pdf", nargs="?", help="PDF to open at startup instead of using Open PDF")
    args = parser.parse_args()
    if args.pdf and not os.path.isfile(args.pdf):
        parser.error(f"no such file: {args.pdf}")

    config = load_config(os.path.join(_HERE, "config.yaml"))
    cache_dir_abs = os.path.abspath(config["cache"]["dir"])
    os.makedirs(cache_dir_abs, exist_ok=True)

    engine, voice, is_local = build_engine(config)
    controller = PlaybackController(config, engine, config["tts"]["engine"], voice, is_local)

    if args.pdf:
        controller.load_pdf(args.pdf, extractor_name=controller.extractor_name)

    root_path = os.environ.get("ROOT_PATH") or os.environ.get("GRADIO_ROOT_PATH") or ""
    app = create_app(controller, root_path=root_path)

    host = os.environ.get("HOST", config["server"]["host"])
    port = int(os.environ.get("PORT", config["server"]["port"]))
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
