"""Track a device by its manufacturer data instead of its address.

Some devices (earbuds with Google Fast Pair, for example) change their
Bluetooth address every few minutes but always send the same manufacturer
data. Bermuda can only follow addresses, iBeacons and IRKs, so for these
devices BLE Radar listens to Home Assistant's Bluetooth scanners itself:

* every advertisement with the manufacturer data of the device, whatever its
  address, adds the RSSI measured by each scanner that heard it;
* the RSSI of each scanner is smoothed (median over a short window) and
  converted to a distance with the same formula and settings as Bermuda
  (reference power, attenuation, RSSI offset per scanner);
* each scanner is named like the proxy of Bermuda's "Distance to ..." sensors,
  so the map recorded with Bermuda's sensors works as it is.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
import re
import statistics
import time
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import slugify

from .fingerprint import DISTANCE_TO_MARKER, proxy_key

BERMUDA_DOMAIN = "bermuda"
# Bermuda's defaults, used when Bermuda is not set up
DEFAULT_REF_POWER = -55.0
DEFAULT_ATTENUATION = 3.0

# RSSI samples used for the median, and how long a scanner counts without news
WINDOW_SECONDS = 20.0
STALE_SECONDS = 30.0
REFRESH_SECONDS = 5

_RANGE_UNIQUE_ID = re.compile(r"([0-9a-f]{2}(?::[0-9a-f]{2}){5})_range$", re.IGNORECASE)
_NAME_SUFFIX = re.compile(r"\s*\([0-9A-Fa-f:]{17}\)$")


@dataclass(frozen=True)
class Pattern:
    """Manufacturer id and exact manufacturer data that identify a device."""

    manufacturer_id: int
    data: bytes

    @classmethod
    def from_config(cls, config: dict[str, Any]) -> Pattern | None:
        try:
            return cls(int(config["manufacturer_id"]), bytes.fromhex(str(config["data"])))
        except (KeyError, TypeError, ValueError):
            return None

    def matches(self, manufacturer_data: dict[int, bytes]) -> bool:
        return manufacturer_data.get(self.manufacturer_id) == self.data


def rssi_to_metres(rssi: float, ref_power: float, attenuation: float) -> float:
    """Bermuda's log-distance model."""
    return 10 ** ((ref_power - rssi) / (10 * attenuation))


class RssiWindow:
    """Recent RSSI samples of each scanner."""

    def __init__(self) -> None:
        self._samples: dict[str, deque[tuple[float, float]]] = {}

    def add(self, source: str, rssi: float, now: float) -> None:
        samples = self._samples.setdefault(source, deque())
        samples.append((now, rssi))
        while samples and now - samples[0][0] > WINDOW_SECONDS:
            samples.popleft()

    def medians(self, now: float) -> dict[str, float]:
        """Median RSSI of the scanners heard in the last STALE_SECONDS."""
        result: dict[str, float] = {}
        for source in list(self._samples):
            samples = self._samples[source]
            if not samples or now - samples[-1][0] > STALE_SECONDS:
                del self._samples[source]
                continue
            recent = [r for t, r in samples if now - t <= WINDOW_SECONDS]
            result[source] = statistics.median(recent) if recent else samples[-1][1]
        return result


def bermuda_proxy_names(hass: HomeAssistant) -> dict[str, str]:
    """Proxy key of each scanner address, from Bermuda's distance sensors.

    The unique id of "Distance to <scanner>" ends with the scanner address
    (its Wi-Fi MAC for ESPHome proxies); the proxy key is the end of the
    entity id, as for every distance sensor used by BLE Radar.
    """
    names: dict[str, str] = {}
    for entity in er.async_get(hass).entities.values():
        if entity.platform != BERMUDA_DOMAIN or DISTANCE_TO_MARKER not in entity.entity_id:
            continue
        if "unfiltered" in entity.entity_id:
            continue
        if match := _RANGE_UNIQUE_ID.search(entity.unique_id or ""):
            names.setdefault(match.group(1).lower(), proxy_key(entity.entity_id))
    return names


def bermuda_settings(hass: HomeAssistant) -> tuple[float, float, dict[str, float]]:
    """Reference power, attenuation and RSSI offsets set in Bermuda."""
    entry = next(iter(hass.config_entries.async_entries(BERMUDA_DOMAIN)), None)
    options = entry.options if entry is not None else {}
    try:
        ref_power = float(options.get("ref_power", DEFAULT_REF_POWER))
        attenuation = float(options.get("attenuation", DEFAULT_ATTENUATION)) or DEFAULT_ATTENUATION
    except (TypeError, ValueError):
        ref_power, attenuation = DEFAULT_REF_POWER, DEFAULT_ATTENUATION
    offsets: dict[str, float] = {}
    for address, value in (options.get("rssi_offsets") or {}).items():
        try:
            offsets[str(address).lower()] = float(value)
        except (TypeError, ValueError):
            continue
    return ref_power, attenuation, offsets


# --- Home Assistant Bluetooth (imported lazily: it needs the bluetooth stack)


def _register(
    hass: HomeAssistant, manufacturer_id: int, handler: Callable[[Any, Any], None]
) -> CALLBACK_TYPE:
    # pylint: disable-next=import-outside-toplevel
    from homeassistant.components import bluetooth

    return bluetooth.async_register_callback(
        hass,
        handler,
        bluetooth.BluetoothCallbackMatcher(manufacturer_id=manufacturer_id, connectable=False),
        bluetooth.BluetoothScanningMode.PASSIVE,
    )


def _scanner_rssi(hass: HomeAssistant, address: str) -> list[tuple[str, float]]:
    """RSSI of the last advertisement of `address` heard by each scanner."""
    # pylint: disable-next=import-outside-toplevel
    from homeassistant.components import bluetooth

    return [
        (device.scanner.source, float(device.advertisement.rssi))
        for device in bluetooth.async_scanner_devices_by_address(hass, address, connectable=False)
    ]


def _scanner_name(hass: HomeAssistant, source: str) -> str | None:
    # pylint: disable-next=import-outside-toplevel
    from homeassistant.components import bluetooth

    scanner = bluetooth.async_scanner_by_source(hass, source)
    return getattr(scanner, "name", None) if scanner is not None else None


class PatternTracker:
    """Distances to each proxy of the device with the given manufacturer data."""

    def __init__(
        self,
        hass: HomeAssistant,
        pattern: Pattern,
        on_distances: Callable[[dict[str, float]], None],
    ) -> None:
        self.hass = hass
        self.pattern = pattern
        self._on_distances = on_distances
        self._window = RssiWindow()
        self._unsubs: list[CALLBACK_TYPE] = []
        self._names: dict[str, str] = {}
        self._names_at = 0.0
        self.last_address: str | None = None

    @callback
    def async_start(self) -> None:
        if "bluetooth" not in self.hass.config.components:
            return
        self._unsubs.append(_register(self.hass, self.pattern.manufacturer_id, self._advertisement))
        self._unsubs.append(
            async_track_time_interval(self.hass, self._refresh, timedelta(seconds=REFRESH_SECONDS))
        )

    @callback
    def async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    @callback
    def _advertisement(self, service_info: Any, _change: Any) -> None:
        if not self.pattern.matches(dict(service_info.manufacturer_data)):
            return
        now = time.monotonic()
        self.last_address = service_info.address
        for source, rssi in _scanner_rssi(self.hass, service_info.address):
            self._window.add(source, rssi, now)
        self._publish(now)

    @callback
    def _refresh(self, _now: Any = None) -> None:
        self._publish(time.monotonic())

    def _publish(self, now: float) -> None:
        ref_power, attenuation, offsets = bermuda_settings(self.hass)
        distances: dict[str, float] = {}
        for source, rssi in self._window.medians(now).items():
            name = self._proxy_name(source)
            rssi += offsets.get(source.lower(), 0.0)
            distance = round(rssi_to_metres(rssi, ref_power, attenuation), 2)
            if name not in distances or distance < distances[name]:
                distances[name] = distance
        self._on_distances(distances)

    def _proxy_name(self, source: str) -> str:
        """Proxy key of a scanner: the same as in Bermuda's sensors."""
        now = time.monotonic()
        if now - self._names_at > 60:
            self._names = bermuda_proxy_names(self.hass)
            self._names_at = now
        candidates = {source.lower()}
        registry = dr.async_get(self.hass)
        for kind in (dr.CONNECTION_BLUETOOTH, dr.CONNECTION_NETWORK_MAC):
            device = registry.async_get_device(connections={(kind, source.lower())}) or registry.async_get_device(
                connections={(kind, source.upper())}
            )
            if device is not None:
                candidates.update(value.lower() for _, value in device.connections)
        for address in candidates:
            if address in self._names:
                return self._names[address]
        name = _scanner_name(self.hass, source) or source
        return slugify(_NAME_SUFFIX.sub("", name)) or source.lower()

