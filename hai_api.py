"""Wrapper around the `hai` command-line client of hai-omni-communication-library.

Every call runs one `hai` process, which opens its own encrypted session to the
Omni panel. Calls are serialized: the panel handles one session at a time well,
and a burst of parallel `hai` processes only makes every one of them slower.

The `hai` program is always run without a shell, with arguments that are
validated integers or fixed keywords, so no request data reaches a shell.
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import os
import subprocess
import threading
import time

_LOGGER = logging.getLogger(__name__)

# Largest unit and zone (including the status-only zones) of any Omni model.
MAX_UNIT_ID = 511
MAX_ZONE_ID = 215

# Omni unit status codes, see omni_protocol.h.
UNIT_STATUS_OFF = 0
UNIT_STATUS_ON = 1
UNIT_STATUS_LEVEL_0 = 100
UNIT_STATUS_LEVEL_100 = 200


class PanelError(Exception):
    """The panel could not be reached, or `hai` printed something unexpected."""


class PanelBusyError(PanelError):
    """Another `hai` call held the panel for too long."""


class PanelTimeoutError(PanelError):
    """`hai` did not finish in time."""


class PanelRangeError(PanelError):
    """`hai` rejected a number as out of range for this panel model."""


@dataclass(frozen=True, slots=True)
class UnitStatus:
    """Status of an Omni unit."""

    unit_id: int
    name: str
    status: int
    status_text: str

    @property
    def is_on(self) -> bool:
        """Return true unless the unit is off or at level 0."""
        return self.status not in (UNIT_STATUS_OFF, UNIT_STATUS_LEVEL_0)


@dataclass(frozen=True, slots=True)
class ZoneStatus:
    """Status of an Omni zone."""

    zone_id: int
    name: str
    loop: int
    status: str
    latch_status: str
    arm_status: str
    trouble: bool


@dataclass(frozen=True, slots=True)
class TempStatus:
    """Temperature reported by a zone (auxiliary sensor) or thermostat.

    The panel stores one raw byte per reading; `hai` prints it rounded to
    whole degrees Fahrenheit and in 0.5 degree Celsius steps. Humidity sensors
    use the same format, with 0-100 F meaning 0-100 % relative humidity.
    """

    zone_id: int
    name: str
    fahrenheit: int
    celsius: float


def _parse_unit_line(line: str) -> UnitStatus | None:
    """Parse a `hai -r units` line: id,name,status,status text,time."""
    try:
        unit_id, rest = line.split(",", 1)
        name, status, status_text, _time = rest.rsplit(",", 3)
        return UnitStatus(int(unit_id), name.strip(), int(status), status_text.strip())
    except ValueError:
        return None


def _parse_zone_line(line: str) -> ZoneStatus | None:
    """Parse a `hai -r zones` line: id,name,loop,status,latch,arming,[LT]."""
    try:
        zone_id, rest = line.split(",", 1)
        name, loop, status, latch, arm, tail = rest.rsplit(",", 5)
        return ZoneStatus(
            int(zone_id),
            name.strip(),
            int(loop),
            status.strip(),
            latch.strip(),
            arm.strip(),
            trouble=tail.strip() == "LT",
        )
    except ValueError:
        return None


def _parse_temp_line(line: str) -> TempStatus | None:
    """Parse a `hai -r temps` line: id,name,fahrenheit,celsius."""
    try:
        zone_id, rest = line.split(",", 1)
        name, fahrenheit, celsius = rest.rsplit(",", 2)
        return TempStatus(int(zone_id), name.strip(), int(fahrenheit), float(celsius))
    except ValueError:
        return None


class HaiPanel:
    """Run `hai` commands against the Omni panel."""

    def __init__(
        self,
        *,
        binary: str = "hai",
        config_path: str = "/etc/hai-proxy/hai.conf",
        timeout: float = 10.0,
        entity_cache_ttl: float = 3600.0,
    ) -> None:
        """Initialize the panel wrapper."""
        self._binary = binary
        self._timeout = timeout
        self._entity_cache_ttl = entity_cache_ttl
        # `hai` reads the location of its configuration from HAICONF. Nothing
        # else from our environment is passed to it.
        self._env = {
            "HAICONF": config_path,
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "LANG": "C.UTF-8",
        }
        self._panel_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._cache: dict[str, tuple[float, frozenset[int]]] = {}

    def _run(self, *args: str) -> list[str]:
        """Run `hai` in CSV mode and return its non-empty output lines."""
        cmd = [self._binary, "-r", *args]
        if not self._panel_lock.acquire(timeout=self._timeout):
            raise PanelBusyError("panel is busy")
        try:
            proc = subprocess.run(  # noqa: S603 - fixed argv, no shell
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=self._timeout,
                env=self._env,
                check=False,
            )
        except subprocess.TimeoutExpired as err:
            raise PanelTimeoutError(f"hai {args[0]} timed out") from err
        except OSError as err:
            raise PanelError(f"cannot run hai: {err}") from err
        finally:
            self._panel_lock.release()

        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        # `hai` prints its errors on stdout, and does not always exit non-zero.
        errors = [line for line in lines if line.lstrip().lower().startswith(("error", "bad config"))]
        if proc.returncode != 0 or errors:
            detail = "; ".join(errors) or proc.stderr.strip() or "no output"
            if any("not in range" in line for line in errors):
                raise PanelRangeError(f"hai {args[0]}: {detail}")
            raise PanelError(f"hai {args[0]} exited with {proc.returncode}: {detail}")
        return lines

    def _active_ids(self, kind: str) -> frozenset[int]:
        """Return the ids of the named units or zones, cached for a while."""
        now = time.monotonic()
        with self._cache_lock:
            cached = self._cache.get(kind)
        if cached and now - cached[0] < self._entity_cache_ttl:
            return cached[1]

        parse = _parse_unit_line if kind == "units" else _parse_zone_line
        try:
            lines = self._run(kind)
        except PanelError:
            if cached:
                _LOGGER.warning("Could not refresh the %s list; using the cached one", kind)
                return cached[1]
            raise
        ids = frozenset(
            entity.unit_id if isinstance(entity, UnitStatus) else entity.zone_id
            for line in lines
            if (entity := parse(line)) is not None
        )
        with self._cache_lock:
            self._cache[kind] = (now, ids)
        _LOGGER.info("Panel has %d active %s", len(ids), kind)
        return ids

    def unit_status(self, unit_id: int) -> UnitStatus | None:
        """Return the status of a named unit, or None if there is no such unit."""
        if unit_id not in self._active_ids("units"):
            return None
        for line in self._run("units", str(unit_id), str(unit_id)):
            if (unit := _parse_unit_line(line)) and unit.unit_id == unit_id:
                return unit
        raise PanelError(f"no status for unit {unit_id} in hai output")

    def zone_status(self, zone_id: int) -> ZoneStatus | None:
        """Return the status of a named zone, or None if there is no such zone."""
        if zone_id not in self._active_ids("zones"):
            return None
        for line in self._run("zones", str(zone_id), str(zone_id)):
            if (zone := _parse_zone_line(line)) and zone.zone_id == zone_id:
                return zone
        raise PanelError(f"no status for zone {zone_id} in hai output")

    def temp_status(self, zone_id: int) -> TempStatus | None:
        """Return the temperature of a zone or thermostat, or None if it has none.

        Temperature zones are often left unnamed, so unlike units and zones they
        are not checked against the list of named ones: `hai temps` given a
        number prints a line only if that number reports a temperature.
        """
        try:
            lines = self._run("temps", str(zone_id), str(zone_id))
        except PanelRangeError:
            # Beyond the number of temperatures of this panel model.
            return None
        for line in lines:
            if (temp := _parse_temp_line(line)) and temp.zone_id == zone_id:
                return temp
        if lines:
            raise PanelError(f"unexpected hai temps output for {zone_id}")
        return None

    def has_unit(self, unit_id: int) -> bool:
        """Return true if the unit is a named unit of the panel."""
        return unit_id in self._active_ids("units")

    def unit_on(self, unit_id: int) -> None:
        """Turn a unit on."""
        self._run("unit", str(unit_id), "on")

    def unit_off(self, unit_id: int) -> None:
        """Turn a unit off."""
        self._run("unit", str(unit_id), "off")

    def unit_level(self, unit_id: int, level: int) -> None:
        """Set a unit to a level of 0-100 percent."""
        if not 0 <= level <= 100:
            raise ValueError("level must be 0-100")
        self._run("unit", str(unit_id), "level", str(level))
