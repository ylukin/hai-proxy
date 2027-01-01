"""hai-proxy: a small authenticated REST API for an HAI / Leviton Omni panel."""

from __future__ import annotations

from collections.abc import Iterable
import hashlib
import hmac
import logging
from logging.handlers import RotatingFileHandler
import os
import time
from typing import Any

from flask import Flask, Response, g, jsonify, request
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from hai_api import (
    MAX_UNIT_ID,
    MAX_ZONE_ID,
    HaiPanel,
    PanelBusyError,
    PanelError,
    PanelTimeoutError,
)

_LOGGER = logging.getLogger("hai_proxy")

DEFAULT_TOKEN_FILE = "/run/secrets/hai_proxy_token"  # noqa: S105 - a path
MIN_TOKEN_LENGTH = 32
# Requests that need no token: a liveness probe that never touches the panel.
PUBLIC_ENDPOINTS = frozenset({"healthz"})


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def load_tokens(path: str) -> list[bytes]:
    """Read the API tokens, one per line, and return their SHA-256 digests.

    Several tokens may be listed to rotate them without downtime. Blank lines
    and lines starting with # are ignored.
    """
    try:
        with open(path, encoding="utf-8") as file:
            lines = file.read().splitlines()
    except OSError as err:
        raise RuntimeError(f"cannot read the API token file {path}: {err}") from err

    tokens = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    if not tokens:
        raise RuntimeError(f"no API token in {path}")
    if short := [t for t in tokens if len(t) < MIN_TOKEN_LENGTH]:
        raise RuntimeError(
            f"{len(short)} API token(s) in {path} are shorter than {MIN_TOKEN_LENGTH} characters"
        )
    return [_digest(token) for token in tokens]


def _token_is_valid(presented: str, digests: Iterable[bytes]) -> bool:
    """Compare in constant time against every configured token."""
    candidate = _digest(presented)
    valid = False
    for digest in digests:
        valid |= hmac.compare_digest(candidate, digest)
    return valid


def _error(status: int, message: str, headers: dict[str, str] | None = None) -> Response:
    response = jsonify({"error": message})
    response.status_code = status
    if headers:
        response.headers.update(headers)
    return response


def _configure_logging() -> None:
    root = logging.getLogger()
    if root.handlers:
        return
    level = os.environ.get("HAI_PROXY_LOG_LEVEL", "INFO").upper()
    formatter = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file := os.environ.get("HAI_PROXY_LOG_FILE"):
        handlers.append(RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=10))
    for handler in handlers:
        handler.setFormatter(formatter)
        root.addHandler(handler)
    root.setLevel(level)


def create_app(
    *, panel: HaiPanel | None = None, token_digests: list[bytes] | None = None
) -> Flask:
    """Create the WSGI application."""
    _configure_logging()

    if token_digests is None:
        token_digests = load_tokens(os.environ.get("HAI_PROXY_TOKEN_FILE", DEFAULT_TOKEN_FILE))
    if panel is None:
        panel = HaiPanel(
            binary=os.environ.get("HAI_BINARY", "hai"),
            config_path=os.environ.get("HAI_CONF", "/etc/hai-proxy/hai.conf"),
            timeout=float(os.environ.get("HAI_TIMEOUT", "10")),
            entity_cache_ttl=float(os.environ.get("HAI_ENTITY_CACHE_TTL", "3600")),
        )

    app = Flask(__name__)
    # Bodies are a few bytes of JSON; refuse anything larger.
    app.config["MAX_CONTENT_LENGTH"] = 1024
    app.json.sort_keys = False
    # The app is only reachable through one reverse proxy (nginx-proxy), which
    # sets X-Forwarded-For; trust exactly one hop so logs show the real client.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)  # type: ignore[method-assign]

    @app.before_request
    def authenticate() -> Response | None:
        g.start = time.monotonic()
        if request.endpoint in PUBLIC_ENDPOINTS:
            return None
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return _error(
                401, "Unauthorized", {"WWW-Authenticate": 'Bearer realm="hai-proxy"'}
            )
        if not _token_is_valid(token.strip(), token_digests):
            _LOGGER.warning(
                "Rejected invalid token from %s for %s %s",
                request.remote_addr,
                request.method,
                request.path,
            )
            return _error(
                401,
                "Unauthorized",
                {"WWW-Authenticate": 'Bearer realm="hai-proxy", error="invalid_token"'},
            )
        return None

    @app.after_request
    def finish(response: Response) -> Response:
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        if request.endpoint not in PUBLIC_ENDPOINTS:
            elapsed = time.monotonic() - g.get("start", time.monotonic())
            _LOGGER.info(
                "%s %s %s %s %.0fms",
                request.remote_addr,
                request.method,
                request.path,
                response.status_code,
                elapsed * 1000,
            )
        return response

    @app.errorhandler(HTTPException)
    def http_error(err: HTTPException) -> Response:
        return _error(err.code or 500, err.name)

    @app.errorhandler(PanelBusyError)
    def panel_busy(err: PanelBusyError) -> Response:
        _LOGGER.warning("%s", err)
        return _error(503, "Panel busy")

    @app.errorhandler(PanelTimeoutError)
    def panel_timeout(err: PanelTimeoutError) -> Response:
        _LOGGER.error("%s", err)
        return _error(504, "Panel timeout")

    @app.errorhandler(PanelError)
    def panel_error(err: PanelError) -> Response:
        _LOGGER.error("%s", err)
        return _error(502, "Panel error")

    @app.errorhandler(Exception)
    def unexpected_error(err: Exception) -> Response:
        _LOGGER.exception("Unexpected error for %s %s", request.method, request.path)
        return _error(500, "Internal Server Error")

    @app.get("/healthz")
    def healthz() -> Response:
        return jsonify({"status": "ok"})

    @app.get(f"/api/light/<int(min=1, max={MAX_UNIT_ID}):unit_id>")
    def light_get_status(unit_id: int) -> Response:
        unit = panel.unit_status(unit_id)
        if unit is None:
            return _error(404, "Not Found")
        return jsonify(
            {
                "unit_id": unit.unit_id,
                "name": unit.name,
                # Despite its name this is the raw Omni unit status (0 off,
                # 1 on, 100-200 level 0-100 %, ...); clients rely on it.
                "brightness_level": unit.status,
                "status_text": unit.status_text,
                "is_on": unit.is_on,
            }
        )

    @app.put(f"/api/light/<int(min=1, max={MAX_UNIT_ID}):unit_id>")
    def light_update_state(unit_id: int) -> Response:
        body: Any = request.get_json(silent=True)
        if not isinstance(body, dict):
            return _error(400, "Expected a JSON object")

        is_on = body.get("is_on")
        level = body.get("brightness_level")
        if is_on is not None and not isinstance(is_on, bool):
            return _error(400, "is_on must be true or false")
        # bool is a subclass of int; reject true/false as a level.
        if level is not None and (
            isinstance(level, bool) or not isinstance(level, int) or not 0 <= level <= 100
        ):
            return _error(400, "brightness_level must be an integer from 0 to 100")
        if is_on is None and level is None:
            return _error(400, "Expected is_on or brightness_level")

        if not panel.has_unit(unit_id):
            return _error(404, "Not Found")

        if is_on is False:
            panel.unit_off(unit_id)
            return jsonify({"unit_id": unit_id, "is_on": False})
        if level is not None:
            panel.unit_level(unit_id, level)
            return jsonify({"unit_id": unit_id, "is_on": level > 0, "brightness_level": level})
        panel.unit_on(unit_id)
        return jsonify({"unit_id": unit_id, "is_on": True})

    @app.get(f"/api/zone/<int(min=1, max={MAX_ZONE_ID}):zone_id>")
    def zone_get_status(zone_id: int) -> Response:
        zone = panel.zone_status(zone_id)
        if zone is None:
            return _error(404, "Not Found")
        return jsonify(
            {
                "zone_id": zone.zone_id,
                "name": zone.name,
                "zone_status": zone.status,
                "zone_latch_status": zone.latch_status,
                "zone_arm_status": zone.arm_status,
                "zone_trouble": zone.trouble,
            }
        )

    @app.get(f"/api/temp/<int(min=1, max={MAX_ZONE_ID}):zone_id>")
    def temp_get_status(zone_id: int) -> Response:
        temp = panel.temp_status(zone_id)
        if temp is None:
            return _error(404, "Not Found")
        return jsonify(
            {
                "zone_id": temp.zone_id,
                "name": temp.name,
                "temperature_f": temp.fahrenheit,
                "temperature_c": temp.celsius,
            }
        )

    return app


if __name__ == "__main__":
    # Development only; production runs under gunicorn (see gunicorn.conf.py).
    create_app().run(host="127.0.0.1", port=7881)
