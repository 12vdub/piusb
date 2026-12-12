"""FastAPI configuration and status server for pi-keymux."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import re
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel

from .actions import execute_http
from .config import BACKUP_DIR, CONFIG_PATH, ConfigError, load_config, restore_backup, save_config
from .ipc import request as daemon_request

STATIC_DIR = Path(__file__).parent / "static"
SESSION_KEY_PATH = Path("/etc/pi-keymux/session.key")


class LoginBody(BaseModel):
    password: str


class PasswordBody(BaseModel):
    password: str


def _read_config() -> dict[str, Any]:
    try:
        return load_config(CONFIG_PATH).model_dump(mode="json")
    except ConfigError as exc:
        raise HTTPException(503, str(exc)) from exc


def _hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 310_000)
    return f"pbkdf2_sha256${salt.hex()}${digest.hex()}"


def _verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, salt, digest = encoded.split("$", 2)
        if algorithm != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 310_000)
        return hmac.compare_digest(actual.hex(), digest)
    except (ValueError, TypeError):
        return False


def _secret() -> bytes:
    try:
        value = SESSION_KEY_PATH.read_bytes()
    except OSError:
        SESSION_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
        value = secrets.token_bytes(32)
        try:
            fd = os.open(SESSION_KEY_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o640)
            with os.fdopen(fd, "wb") as stream:
                stream.write(value)
        except FileExistsError:
            value = SESSION_KEY_PATH.read_bytes()
    return value


def _session_cookie() -> str:
    expiry = str(int(time.time()) + 12 * 60 * 60)
    signature = hmac.new(_secret(), expiry.encode(), hashlib.sha256).hexdigest()
    return f"{expiry}.{signature}"


def _valid_session(cookie: str | None) -> bool:
    if not cookie:
        return False
    try:
        expiry, signature = cookie.split(".", 1)
        if int(expiry) < time.time():
            return False
        expected = hmac.new(_secret(), expiry.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature, expected)
    except (ValueError, OSError):
        return False


def create_app() -> FastAPI:
    app = FastAPI(title="pi-keymux", docs_url=None, redoc_url=None)

    @app.middleware("http")
    async def require_session(request: Request, call_next):
        path = request.url.path
        if path.startswith("/api") and path not in {"/api/login", "/api/auth"}:
            config = _read_config()
            password_hash = config.get("web", {}).get("password_hash")
            if password_hash and not _valid_session(request.cookies.get("pi_keymux_session")):
                return JSONResponse({"detail": "authentication required"}, status_code=401)
        return await call_next(request)

    @app.get("/")
    async def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/healthz")
    async def healthz():
        try:
            status = daemon_request({"op": "status"}, timeout=1)
            return {"ok": True, "daemon": status.get("ok", False)}
        except (OSError, TimeoutError, ValueError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)

    @app.post("/api/login")
    async def login(body: LoginBody):
        config = _read_config()
        encoded = config.get("web", {}).get("password_hash")
        if not encoded:
            return {"ok": True, "auth_required": False}
        if not _verify_password(body.password, encoded):
            raise HTTPException(401, "incorrect password")
        response = JSONResponse({"ok": True})
        response.set_cookie("pi_keymux_session", _session_cookie(), httponly=True, samesite="strict", secure=False, max_age=43200)
        return response

    @app.post("/api/logout")
    async def logout():
        response = JSONResponse({"ok": True})
        response.delete_cookie("pi_keymux_session")
        return response

    @app.post("/api/password")
    async def set_password(body: PasswordBody):
        if len(body.password) < 12:
            raise HTTPException(422, "password must be at least 12 characters")
        config = _read_config()
        config.setdefault("web", {})["password_hash"] = _hash_password(body.password)
        try:
            save_config(config, CONFIG_PATH)
        except (ConfigError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc
        response = JSONResponse({"ok": True})
        response.set_cookie("pi_keymux_session", _session_cookie(), httponly=True, samesite="strict", secure=False, max_age=43200)
        return response

    @app.get("/api/auth")
    async def auth_status():
        config = _read_config()
        required = bool(config.get("web", {}).get("password_hash"))
        return {"required": required}

    @app.get("/api/status")
    async def status(since: int = 0):
        try:
            daemon_status = daemon_request({"op": "status", "since": since})
            return {"daemon": daemon_status, "config": _read_config()}
        except (OSError, TimeoutError, ValueError) as exc:
            raise HTTPException(503, f"daemon unavailable: {exc}") from exc

    @app.get("/api/devices")
    async def devices():
        try:
            result = daemon_request({"op": "devices"})
        except (OSError, TimeoutError, ValueError) as exc:
            raise HTTPException(503, f"daemon unavailable: {exc}") from exc
        if not result.get("ok"):
            raise HTTPException(503, result.get("error", "device query failed"))
        return result

    @app.put("/api/config")
    async def put_config(request: Request):
        try:
            payload = await request.json()
            config = save_config(payload, CONFIG_PATH)
        except (ValueError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return config.model_dump(mode="json")

    @app.get("/api/backups")
    async def backups():
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        return {"backups": [path.name for path in sorted(BACKUP_DIR.glob("config-*.json"), reverse=True)]}

    @app.post("/api/backups/{name}/restore")
    async def backup_restore(name: str):
        try:
            config = restore_backup(name, CONFIG_PATH, BACKUP_DIR)
        except (ConfigError, OSError) as exc:
            raise HTTPException(422, str(exc)) from exc
        return config.model_dump(mode="json")

    @app.get("/api/config/export")
    async def config_export():
        return _read_config()

    @app.post("/api/capture")
    async def capture():
        try:
            return daemon_request({"op": "capture"})
        except (OSError, TimeoutError, ValueError) as exc:
            raise HTTPException(503, str(exc)) from exc

    @app.post("/api/action/test")
    async def action_test(request: Request):
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(422, "request body must be an object")
        action = body.get("action", body)
        if not isinstance(action, dict):
            raise HTTPException(422, "action must be a JSON object")
        if action.get("transport") == "http":
            try:
                return await asyncio.to_thread(execute_http, action)
            except Exception as exc:
                raise HTTPException(502, f"HTTP action failed: {exc}") from exc
        try:
            result = await asyncio.to_thread(daemon_request, {"op": "test_action", "action": action}, timeout=12)
        except Exception as exc:
            raise HTTPException(503, f"daemon action test failed: {exc}") from exc
        if not result.get("ok"):
            raise HTTPException(502, result.get("error", "action test failed"))
        return result

    @app.post("/api/macro/test")
    async def macro_test(request: Request):
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(422, "request body must be an object")
        try:
            result = await asyncio.to_thread(
                daemon_request, {"op": "test_macro", "action": body.get("action", {})}, timeout=3
            )
        except Exception as exc:
            raise HTTPException(503, f"daemon macro test failed: {exc}") from exc
        if not result.get("ok"):
            raise HTTPException(422, result.get("error", "macro test failed"))
        return result

    @app.post("/api/bluetooth")
    async def bluetooth(request: Request):
        body = await request.json()
        if not isinstance(body, dict):
            raise HTTPException(422, "request body must be an object")
        operation = body.get("operation")
        address = str(body.get("address", ""))
        if operation in {"pair", "trust", "connect", "remove"}:
            if not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", address):
                raise HTTPException(422, "a Bluetooth MAC address is required")
        if operation not in {"scan", "pair", "trust", "connect", "remove", "devices"}:
            raise HTTPException(422, "unsupported Bluetooth operation")
        commands = ["scan on", "devices"] if operation == "scan" else [operation] if operation == "devices" else [f"{operation} {address}"]
        if operation == "scan" and body.get("enabled") is False:
            commands = ["scan off"]
        try:
            completed = await asyncio.to_thread(
                subprocess.run, ["bluetoothctl", *commands[0].split()],
                capture_output=True, text=True, timeout=20, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HTTPException(502, f"bluetoothctl failed: {exc}") from exc
        if completed.returncode:
            raise HTTPException(502, completed.stderr.strip() or completed.stdout.strip())
        return {"ok": True, "output": completed.stdout}

    @app.websocket("/ws/events")
    async def websocket_events(websocket: WebSocket):
        config = _read_config()
        password_hash = config.get("web", {}).get("password_hash")
        if password_hash and not _valid_session(websocket.cookies.get("pi_keymux_session")):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        cursor = 0
        try:
            while True:
                try:
                    update = await asyncio.to_thread(daemon_request, {"op": "status", "since": cursor}, 2)
                    for event in update.get("events", []):
                        cursor = max(cursor, int(event["id"]))
                    await websocket.send_json(update)
                except (OSError, TimeoutError, ValueError) as exc:
                    await websocket.send_json({"ok": False, "error": str(exc)})
                await asyncio.sleep(0.35)
        except WebSocketDisconnect:
            return

    return app


app = create_app()


def main() -> None:
    import uvicorn

    config = _read_config()
    web_config = config.get("web", {})
    uvicorn.run(
        "pi_keymux.web:app",
        host=str(web_config.get("host", "0.0.0.0")),
        port=int(web_config.get("port", 8080)),
        log_level=str(web_config.get("log_level", "info")),
    )


if __name__ == "__main__":
    main()
