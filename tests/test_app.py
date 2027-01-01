"""Tests for hai-proxy, with the `hai` program replaced by canned output."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

import app as app_module
import hai_api

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}

UNITS = "1,Kitchen,0,Off,0\n2,Hall, upstairs,150,Level 50,0\n"
ZONES = "1,Front Door,253,Secure,Latch Secure,Disarmed,\n2,Garage,1,Not ready,Latch Tripped,User bypass,LT\n\n"
TEMPS = "10,Zone  10,51,10.5\n11,Outdoor, north side,39,4.0\n12,Zone  12,60,15.5\n"
MAX_TEMPS = 176

class FakeHai:
    """Record `hai` invocations and answer with canned output."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.returncode = 0
        self.stdout_override: str | None = None
        self.raise_exc: BaseException | None = None

    def __call__(self, cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert isinstance(cmd, list), "must not use a shell"
        assert "shell" not in kwargs
        assert kwargs["env"]["HAICONF"] == "/etc/hai-proxy/hai.conf"
        self.calls.append(cmd)
        if self.raise_exc:
            raise self.raise_exc
        args = cmd[2:]
        if self.stdout_override is not None:
            out = self.stdout_override
        elif args[0] == "units":
            lines = UNITS.splitlines()
            out = UNITS if len(args) == 1 else "\n".join(line for line in lines if line.startswith(f"{args[1]},"))
        elif args[0] == "zones":
            lines = ZONES.splitlines()
            out = ZONES if len(args) == 1 else "\n".join(line for line in lines if line.startswith(f"{args[1]},"))
        elif args[0] == "temps":
            if int(args[1]) > MAX_TEMPS:
                out = f"error: temp not in range from 1 to {MAX_TEMPS}\n"
            else:
                out = "\n".join(line for line in TEMPS.splitlines() if line.startswith(f"{args[1]},"))
        else:
            out = ""
        return subprocess.CompletedProcess(cmd, self.returncode, out, "")


@pytest.fixture
def fake_hai(monkeypatch: pytest.MonkeyPatch) -> FakeHai:
    fake = FakeHai()
    monkeypatch.setattr(hai_api.subprocess, "run", fake)
    return fake


@pytest.fixture
def client(fake_hai: FakeHai):
    application = app_module.create_app(
        panel=hai_api.HaiPanel(timeout=1), token_digests=[app_module._digest(TOKEN)]
    )
    return application.test_client()


# --- Authentication ---------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer"},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": "Bearer " + "x" * 40},
        {"Authorization": f"Bearer {TOKEN}x"},
    ],
)
@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", "/api/light/1"), ("PUT", "/api/light/1"), ("GET", "/api/zone/1"), ("GET", "/nope")],
)
def test_requires_token(client, fake_hai: FakeHai, headers, method, path) -> None:
    resp = client.open(path, method=method, headers=headers, json={"is_on": True})
    assert resp.status_code == 401
    assert resp.headers["WWW-Authenticate"].startswith("Bearer")
    assert fake_hai.calls == []


def test_bearer_scheme_case_insensitive(client) -> None:
    resp = client.get("/api/light/1", headers={"Authorization": f"bearer {TOKEN}"})
    assert resp.status_code == 200


def test_healthz_is_public_and_does_not_touch_panel(client, fake_hai: FakeHai) -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json == {"status": "ok"}
    assert fake_hai.calls == []


def test_load_tokens(tmp_path) -> None:
    path = tmp_path / "tokens"
    path.write_text(f"# comment\n\n{TOKEN}\n{'u' * 32}\n")
    digests = app_module.load_tokens(str(path))
    assert len(digests) == 2
    assert app_module._token_is_valid("u" * 32, digests)
    assert not app_module._token_is_valid("u" * 31, digests)


@pytest.mark.parametrize("content", ["", "# only a comment\n", "short\n"])
def test_load_tokens_rejects_bad_files(tmp_path, content) -> None:
    path = tmp_path / "tokens"
    path.write_text(content)
    with pytest.raises(RuntimeError):
        app_module.load_tokens(str(path))


def test_missing_token_file_fails_closed(tmp_path) -> None:
    with pytest.raises(RuntimeError):
        app_module.load_tokens(str(tmp_path / "missing"))


# --- Units ------------------------------------------------------------------


def test_get_light(client, fake_hai: FakeHai) -> None:
    resp = client.get("/api/light/2", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json == {
        "unit_id": 2,
        "name": "Hall, upstairs",
        "brightness_level": 150,
        "status_text": "Level 50",
        "is_on": True,
    }
    assert fake_hai.calls == [["hai", "-r", "units"], ["hai", "-r", "units", "2", "2"]]


def test_get_light_off(client) -> None:
    resp = client.get("/api/light/1", headers=AUTH)
    assert resp.json["is_on"] is False


def test_unit_list_is_cached(client, fake_hai: FakeHai) -> None:
    client.get("/api/light/1", headers=AUTH)
    client.get("/api/light/2", headers=AUTH)
    assert fake_hai.calls.count(["hai", "-r", "units"]) == 1


@pytest.mark.parametrize("path", ["/api/light/3", "/api/light/0", "/api/light/512", "/api/light/-1"])
def test_get_unknown_light(client, path) -> None:
    resp = client.get(path, headers=AUTH)
    assert resp.status_code == 404
    assert resp.json == {"error": "Not Found"}


@pytest.mark.parametrize(
    ("body", "expected_cmd", "expected"),
    [
        ({"is_on": True}, ["unit", "1", "on"], {"unit_id": 1, "is_on": True}),
        ({"is_on": False}, ["unit", "1", "off"], {"unit_id": 1, "is_on": False}),
        ({"is_on": False, "brightness_level": 50}, ["unit", "1", "off"], {"unit_id": 1, "is_on": False}),
        (
            {"is_on": True, "brightness_level": 40},
            ["unit", "1", "level", "40"],
            {"unit_id": 1, "is_on": True, "brightness_level": 40},
        ),
        (
            {"brightness_level": 0},
            ["unit", "1", "level", "0"],
            {"unit_id": 1, "is_on": False, "brightness_level": 0},
        ),
    ],
)
def test_put_light(client, fake_hai: FakeHai, body, expected_cmd, expected) -> None:
    resp = client.put("/api/light/1", headers=AUTH, json=body)
    assert resp.status_code == 200
    assert resp.json == expected
    assert fake_hai.calls[-1] == ["hai", "-r", *expected_cmd]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"foo": 1},
        {"is_on": "true"},
        {"is_on": 1},
        {"brightness_level": True},
        {"brightness_level": "50"},
        {"brightness_level": 50.5},
        {"brightness_level": -1},
        {"brightness_level": 101},
        {"brightness_level": "1; rm -rf /"},
        ["is_on"],
        "on",
    ],
)
def test_put_light_rejects_bad_bodies(client, fake_hai: FakeHai, body) -> None:
    resp = client.put("/api/light/1", headers=AUTH, json=body)
    assert resp.status_code == 400
    assert fake_hai.calls == []


def test_put_light_rejects_non_json(client, fake_hai: FakeHai) -> None:
    resp = client.put("/api/light/1", headers=AUTH, data="is_on=1")
    assert resp.status_code == 400
    assert fake_hai.calls == []


def test_put_light_rejects_large_body(client) -> None:
    resp = client.put(
        "/api/light/1", headers=AUTH, data="{" + " " * 2000 + "}", content_type="application/json"
    )
    assert resp.status_code == 413


def test_put_unknown_light(client, fake_hai: FakeHai) -> None:
    resp = client.put("/api/light/3", headers=AUTH, json={"is_on": True})
    assert resp.status_code == 404
    assert ["hai", "-r", "unit", "3", "on"] not in fake_hai.calls


def test_method_not_allowed(client) -> None:
    resp = client.delete("/api/light/1", headers=AUTH)
    assert resp.status_code == 405
    assert resp.json == {"error": "Method Not Allowed"}


# --- Zones ------------------------------------------------------------------


def test_get_zone(client) -> None:
    resp = client.get("/api/zone/1", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json == {
        "zone_id": 1,
        "name": "Front Door",
        "zone_status": "Secure",
        "zone_latch_status": "Latch Secure",
        "zone_arm_status": "Disarmed",
        "zone_trouble": False,
    }


def test_get_zone_multiword_arm_status_and_trouble(client) -> None:
    resp = client.get("/api/zone/2", headers=AUTH)
    assert resp.json["zone_status"] == "Not ready"
    assert resp.json["zone_arm_status"] == "User bypass"
    assert resp.json["zone_trouble"] is True


@pytest.mark.parametrize("path", ["/api/zone/3", "/api/zone/216"])
def test_get_unknown_zone(client, path) -> None:
    assert client.get(path, headers=AUTH).status_code == 404


# --- Temperatures -----------------------------------------------------------


def test_get_temp(client, fake_hai: FakeHai) -> None:
    resp = client.get("/api/temp/10", headers=AUTH)
    assert resp.status_code == 200
    assert resp.json == {
        "zone_id": 10,
        "name": "Zone  10",
        "temperature_f": 51,
        "temperature_c": 10.5,
    }
    # Not gated on the list of named zones.
    assert fake_hai.calls == [["hai", "-r", "temps", "10", "10"]]


def test_get_temp_name_with_comma(client) -> None:
    resp = client.get("/api/temp/11", headers=AUTH)
    assert resp.json["name"] == "Outdoor, north side"
    assert resp.json["temperature_f"] == 39
    assert resp.json["temperature_c"] == 4.0


@pytest.mark.parametrize("path", ["/api/temp/3", "/api/temp/200", "/api/temp/216"])
def test_get_unknown_temp(client, path) -> None:
    assert client.get(path, headers=AUTH).status_code == 404


def test_unparsable_temp_is_502(client, fake_hai: FakeHai) -> None:
    fake_hai.stdout_override = "10,Zone 10,garbage\n"
    assert client.get("/api/temp/10", headers=AUTH).status_code == 502


def test_temp_requires_token(client) -> None:
    assert client.get("/api/temp/10").status_code == 401


# --- Panel failures ---------------------------------------------------------


def test_panel_failure_is_502_without_details(client, fake_hai: FakeHai) -> None:
    fake_hai.returncode = 1
    fake_hai.stdout_override = "error initializing connection\n"
    resp = client.get("/api/light/1", headers=AUTH)
    assert resp.status_code == 502
    assert resp.json == {"error": "Panel error"}


def test_panel_error_text_with_zero_exit(client, fake_hai: FakeHai) -> None:
    fake_hai.stdout_override = "bad config file name (/etc/hai-proxy/hai.conf)\n"
    assert client.get("/api/light/1", headers=AUTH).status_code == 502


def test_panel_timeout_is_504(client, fake_hai: FakeHai) -> None:
    fake_hai.raise_exc = subprocess.TimeoutExpired(["hai"], 1)
    assert client.get("/api/zone/1", headers=AUTH).status_code == 504


def test_missing_binary_is_502(client, fake_hai: FakeHai) -> None:
    fake_hai.raise_exc = FileNotFoundError("hai")
    assert client.get("/api/zone/1", headers=AUTH).status_code == 502


def test_unparsable_status_is_502(client, fake_hai: FakeHai) -> None:
    client.get("/api/light/1", headers=AUTH)  # fill the unit cache
    fake_hai.stdout_override = "garbage\n"
    assert client.get("/api/light/1", headers=AUTH).status_code == 502


def test_stale_unit_list_used_when_refresh_fails(fake_hai: FakeHai) -> None:
    panel = hai_api.HaiPanel(timeout=1, entity_cache_ttl=0)
    assert panel.has_unit(1)
    fake_hai.returncode = 1
    assert panel.has_unit(1)


def test_busy_panel_is_503(client, fake_hai: FakeHai, monkeypatch) -> None:
    panel = hai_api.HaiPanel(timeout=0.01)
    application = app_module.create_app(panel=panel, token_digests=[app_module._digest(TOKEN)])
    panel._panel_lock.acquire()
    try:
        resp = application.test_client().get("/api/light/1", headers=AUTH)
    finally:
        panel._panel_lock.release()
    assert resp.status_code == 503


def test_security_headers(client) -> None:
    resp = client.get("/api/light/1", headers=AUTH)
    assert resp.headers["Cache-Control"] == "no-store"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    assert resp.mimetype == "application/json"
