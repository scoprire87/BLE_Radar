"""BLE Radar's own tracking engine: distances from the Bluetooth proxies.

BLE Radar listens to Home Assistant's Bluetooth scanners itself (no other
integration needed) and recognises each tracked device by its *target*:

* ``address``: a fixed MAC address (tags, watches, some bands);
* ``ibeacon``: an iBeacon ``<uuid>_<major>_<minor>``, whatever MAC it uses
  (for example the BLE Transmitter of the Home Assistant Android app);
* ``irk``: a phone with a private address, resolved with its IRK;
* ``pattern``: a device that always sends the same manufacturer data
  (earbuds with Google Fast Pair, for example).

For every advertisement of a tracked device the RSSI measured by each
scanner is collected; the median over a short window is converted to a
distance with the log-distance model. Each scanner gets the name of its
device (``Kitchen proxy`` -> ``kitchen_proxy``), which is the key used by the
map, the recorded points and the proxies placed by hand.
"""
from __future__ import annotations

import binascii
from collections import OrderedDict, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
import re
import statistics
import time
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import slugify

from .bluetooth_devices import ibeacon_id, is_private_address, normalize_irk
from .fingerprint import DISTANCE_TO_MARKER, proxy_key

KIND_ADDRESS = "address"
KIND_IBEACON = "ibeacon"
KIND_IRK = "irk"
KIND_PATTERN = "pattern"
KINDS = (KIND_ADDRESS, KIND_IBEACON, KIND_IRK, KIND_PATTERN)

# Log-distance model: RSSI at 1 m and environmental attenuation
DEFAULT_REF_POWER = -55.0
DEFAULT_ATTENUATION = 3.0

# RSSI samples used for the median, and how long a scanner counts without news
WINDOW_SECONDS = 20.0
STALE_SECONDS = 30.0
REFRESH_SECONDS = 5

_MAC = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")
_IBEACON = re.compile(r"^[0-9A-F]{32}_\d+_\d+$")
# manufacturer id and data; "*" at the end: only the start of the data
_PATTERN = re.compile(r"^([0-9a-f]{4}):((?:[0-9a-f]{2}){1,31})(\*?)$")
_RANGE_UNIQUE_ID = re.compile(r"([0-9a-f]{2}(?::[0-9a-f]{2}){5})_range$", re.IGNORECASE)
_NAME_SUFFIX = re.compile(r"\s*\([0-9A-Fa-f:]{17}\)$")


# ---------------------------------------------------------------------------
# What identifies a tracked device
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    """How a tracked device is recognised in the advertisements."""

    kind: str
    value: str  # MAC / iBeacon id (upper case), IRK hex, "mmmm:data" (lower case)

    @classmethod
    def parse(cls, kind: str, value: str) -> Target | None:
        """Validated and normalised target, None if not valid."""
        value = str(value).strip()
        if kind == KIND_ADDRESS:
            value = value.upper().replace("-", ":")
            return cls(kind, value) if _MAC.match(value) else None
        if kind == KIND_IBEACON:
            value = value.upper()
            return cls(kind, value) if _IBEACON.match(value) else None
        if kind == KIND_IRK:
            irk = normalize_irk(value)
            return cls(kind, irk) if irk else None
        if kind == KIND_PATTERN:
            value = value.lower()
            return cls(kind, value) if _PATTERN.match(value) else None
        return None

    @classmethod
    def from_tracker(cls, tracker: dict[str, Any]) -> Target | None:
        """Target of a tracked device in the options (also the 2.6 'pattern')."""
        if isinstance(target := tracker.get("target"), dict):
            return cls.parse(str(target.get("kind")), str(target.get("value", "")))
        if isinstance(pattern := tracker.get("pattern"), dict):
            try:
                return cls.parse(
                    KIND_PATTERN, f"{int(pattern['manufacturer_id']):04x}:{pattern['data']}"
                )
            except (KeyError, TypeError, ValueError):
                return None
        return None

    def as_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "value": self.value}


class Matcher:
    """Tells whether an advertisement comes from a target."""

    def __init__(self, target: Target) -> None:
        self.target = target
        self._cipher: Any = None
        # resolved private addresses (an RPA lives ~15 minutes)
        self._resolved: OrderedDict[str, bool] = OrderedDict()
        if target.kind == KIND_PATTERN:
            mid, data, prefix = _PATTERN.match(target.value).groups()  # type: ignore[union-attr]
            self._manufacturer_id, self._data = int(mid, 16), bytes.fromhex(data)
            self._prefix = bool(prefix)
        elif target.kind == KIND_IRK:
            self._cipher = _cipher_for_irk(bytes.fromhex(target.value))

    def matches(self, address: str, manufacturer_data: dict[int, bytes]) -> bool:
        kind = self.target.kind
        if kind == KIND_ADDRESS:
            return address.upper() == self.target.value
        if kind == KIND_IBEACON:
            beacon = ibeacon_id(manufacturer_data)
            return beacon is not None and beacon[0] == self.target.value
        if kind == KIND_PATTERN:
            data = manufacturer_data.get(self._manufacturer_id)
            if data is None:
                return False
            return data.startswith(self._data) if self._prefix else data == self._data
        if kind == KIND_IRK:
            if self._cipher is None or not is_private_address(address):
                return False
            if (known := self._resolved.get(address)) is not None:
                return known
            resolved = _resolve(self._cipher, address)
            self._resolved[address] = resolved
            if len(self._resolved) > 2000:
                self._resolved.popitem(last=False)
            return resolved
        return False


def _cipher_for_irk(irk: bytes) -> Any:
    try:
        # pylint: disable-next=import-outside-toplevel
        from bluetooth_data_tools import get_cipher_for_irk
    except ImportError:  # pragma: no cover - part of Home Assistant's bluetooth
        return None
    return get_cipher_for_irk(irk)


def _resolve(cipher: Any, address: str) -> bool:
    # pylint: disable-next=import-outside-toplevel
    from bluetooth_data_tools import resolve_private_address

    try:
        return bool(resolve_private_address(cipher, address))
    except (ValueError, binascii.Error):
        return False


# ---------------------------------------------------------------------------
# From RSSI to distance
# ---------------------------------------------------------------------------


def rssi_to_metres(rssi: float, ref_power: float, attenuation: float) -> float:
    """Log-distance model (the same as Bermuda's)."""
    return 10 ** ((ref_power - rssi) / (10 * attenuation))


class RssiWindow:
    """Recent RSSI samples of each scanner."""

    def __init__(self) -> None:
        self._samples: dict[str, deque[tuple[float, float]]] = {}

    def add(self, source: str, rssi: float, when: float) -> None:
        samples = self._samples.setdefault(source, deque())
        samples.append((when, rssi))
        while samples and when - samples[0][0] > WINDOW_SECONDS:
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


# ---------------------------------------------------------------------------
# Names of the proxies
# ---------------------------------------------------------------------------


def bermuda_proxy_names(hass: HomeAssistant) -> dict[str, str]:
    """Proxy key of each scanner address, from Bermuda's distance sensors.

    Only to keep maps recorded with Bermuda: the unique id of "Distance to
    <scanner>" ends with the scanner address, the proxy key is the end of the
    entity id.
    """
    names: dict[str, str] = {}
    for entity in er.async_get(hass).entities.values():
        if entity.platform != "bermuda" or DISTANCE_TO_MARKER not in entity.entity_id:
            continue
        if "unfiltered" in entity.entity_id:
            continue
        if match := _RANGE_UNIQUE_ID.search(entity.unique_id or ""):
            names.setdefault(match.group(1).lower(), proxy_key(entity.entity_id))
    return names


def _mac_neighbours(address: str, spread: int = 3) -> set[str]:
    """The address and the nearby ones (lower case).

    A device has several MACs one after the other (Wi-Fi, Bluetooth, ...):
    Shelly and ESPHome proxies scan with a Bluetooth MAC a few units away from
    the Wi-Fi MAC used by their device and by Bermuda.
    """
    try:
        value = int(address.replace(":", "").replace("-", ""), 16)
    except ValueError:
        return {address.lower()}
    if value >> 48:
        return {address.lower()}
    result = set()
    for delta in range(-spread, spread + 1):
        raw = f"{(value + delta) & 0xFFFFFFFFFFFF:012x}"
        result.add(":".join(raw[i:i + 2] for i in range(0, 12, 2)))
    return result


def _clean_name(name: str) -> str:
    return _NAME_SUFFIX.sub("", name).strip()


class ProxyNames:
    """Name (map key) of each scanner.

    The name is remembered in the map once found, so the recorded points and
    the proxies placed by hand keep matching even if names or integrations
    change later (for example after removing Bermuda).
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._cache: dict[str, str] = {}
        self._bermuda: dict[str, str] = {}
        self._at = -1e9

    def name(self, source: str) -> str:
        now = time.monotonic()
        if now - self._at > 60:
            self._cache.clear()
            self._bermuda = bermuda_proxy_names(self.hass)
            self._at = now
        if (name := self._cache.get(source)) is not None:
            return name
        stored = self._stored()
        found, from_bermuda = self._lookup(source)
        if source.lower() in stored and not from_bermuda:
            name = stored[source.lower()]
        else:
            name = found
            if stored.get(source.lower()) != name:
                stored[source.lower()] = name
                self._save()
        self._cache[source] = name
        return name

    def _stored(self) -> dict[str, str]:
        # pylint: disable-next=import-outside-toplevel
        from .const import DOMAIN

        map_store = self.hass.data.get(DOMAIN, {}).get("map")
        if map_store is None:
            return {}
        return map_store.data.setdefault("proxy_names", {})

    def _save(self) -> None:
        # pylint: disable-next=import-outside-toplevel
        from .const import DOMAIN

        if (map_store := self.hass.data.get(DOMAIN, {}).get("map")) is not None:
            self.hass.async_create_task(map_store.async_save_quietly())

    def _lookup(self, source: str) -> tuple[str, bool]:
        """(name, found through Bermuda's sensors).

        Exact matches first (the scanner address, then the devices having it),
        then the nearby MACs, closest first.
        """
        source = source.lower()
        if source in self._bermuda:
            return self._bermuda[source], True
        name = self._from_address(source)
        if name is not None:
            return name
        for address in sorted(_mac_neighbours(source) - {source}, key=lambda a: _mac_delta(a, source)):
            if address in self._bermuda:
                return self._bermuda[address], True
            if (name := self._from_address(address)) is not None:
                return name
        name = _clean_name(_scanner_name(self.hass, source) or "")
        return (slugify(name) if name else source), False

    def _from_address(self, address: str) -> tuple[str, bool] | None:
        """Name from the devices that have this address, if any."""
        registry = dr.async_get(self.hass)
        devices = {}
        for kind in (dr.CONNECTION_BLUETOOTH, dr.CONNECTION_NETWORK_MAC):
            for value in (address, address.upper()):
                if device := registry.async_get_device(connections={(kind, value)}):
                    devices[device.id] = device
        if not devices:
            return None
        for device in devices.values():
            for _, value in device.connections:
                if value.lower() in self._bermuda:
                    return self._bermuda[value.lower()], True
        # the proxy's own device (Shelly, ESPHome) rather than the "Bluetooth"
        # entry, whose name often ends with the MAC
        for device in sorted(devices.values(), key=lambda d: "(" in (d.name or "")):
            if name := _clean_name(device.name_by_user or device.name or ""):
                return slugify(name), False
        return None


def _mac_delta(address: str, other: str) -> int:
    try:
        return abs(int(address.replace(":", ""), 16) - int(other.replace(":", ""), 16))
    except ValueError:
        return 1 << 48


# ---------------------------------------------------------------------------
# Home Assistant Bluetooth (imported lazily: it needs the bluetooth stack)
# ---------------------------------------------------------------------------


def _register(hass: HomeAssistant, handler: Callable[[Any, Any], None]) -> CALLBACK_TYPE:
    """Every advertisement heard by any scanner."""
    # pylint: disable-next=import-outside-toplevel
    from homeassistant.components import bluetooth

    return bluetooth.async_register_callback(
        hass,
        handler,
        bluetooth.BluetoothCallbackMatcher(connectable=False),
        bluetooth.BluetoothScanningMode.PASSIVE,
    )


def _scanner_samples(hass: HomeAssistant, address: str) -> list[tuple[str, float, float]]:
    """(scanner, RSSI, time) of the last advertisement of `address` per scanner."""
    # pylint: disable-next=import-outside-toplevel
    from homeassistant.components import bluetooth

    now = time.monotonic()
    result = []
    for device in bluetooth.async_scanner_devices_by_address(hass, address, connectable=False):
        previous = getattr(device.scanner, "_previous_service_info", None)
        info = previous.get(address) if isinstance(previous, dict) else None
        when = float(getattr(info, "time", now) or now)
        result.append((device.scanner.source, float(device.advertisement.rssi), when))
    return result


def _scanner_name(hass: HomeAssistant, source: str) -> str | None:
    # pylint: disable-next=import-outside-toplevel
    from homeassistant.components import bluetooth

    scanner = bluetooth.async_scanner_by_source(hass, source)
    return getattr(scanner, "name", None) if scanner is not None else None


# ---------------------------------------------------------------------------
# Trackers
# ---------------------------------------------------------------------------


@dataclass
class DistanceSettings:
    ref_power: float = DEFAULT_REF_POWER
    attenuation: float = DEFAULT_ATTENUATION
    # dB added to the RSSI of a scanner (calibrated in Bermuda), by address
    rssi_offsets: dict[str, float] = field(default_factory=dict)

    def offset(self, source: str) -> float:
        """Offset of a scanner: its address, else the closest nearby MAC."""
        if not self.rssi_offsets:
            return 0.0
        source = source.lower()
        if source in self.rssi_offsets:
            return self.rssi_offsets[source]
        for address in sorted(_mac_neighbours(source), key=lambda a: _mac_delta(a, source)):
            if address in self.rssi_offsets:
                return self.rssi_offsets[address]
        return 0.0


class TargetTracker:
    """Distances from each proxy to one tracked device."""

    def __init__(
        self,
        hub: Hub,
        target: Target,
        on_distances: Callable[[dict[str, float], dict[str, float]], None],
        device: str | None = None,
    ) -> None:
        self.hub = hub
        self.device = device
        self.matcher = Matcher(target)
        self._on_distances = on_distances
        self._window = RssiWindow()
        self._addresses: dict[str, float] = {}  # address -> last heard
        self._last: dict[tuple[str, str], float] = {}  # (scanner, address) -> sample time
        self.last_address: str | None = None

    @property
    def target(self) -> Target:
        return self.matcher.target

    def advertisement(self, address: str, now: float) -> None:
        self._addresses[address] = now
        self.last_address = address
        self._sample(address)
        self.publish(now)

    def refresh(self, now: float) -> None:
        for address, heard in list(self._addresses.items()):
            # Home Assistant calls back only when the advertisement data
            # changes: a device that keeps sending the same data is still
            # heard as long as the scanners keep receiving it.
            heard = max(heard, self._sample(address))
            if now - heard > STALE_SECONDS:
                del self._addresses[address]
                self._last = {k: v for k, v in self._last.items() if k[1] != address}
            else:
                self._addresses[address] = heard
        self.publish(now)

    def _sample(self, address: str) -> float:
        """Add the new RSSI samples of `address`; time it was last heard."""
        latest = float("-inf")
        for source, rssi, when in _scanner_samples(self.hub.hass, address):
            latest = max(latest, when)
            if when <= self._last.get((source, address), float("-inf")):
                continue  # this scanner has not heard it again
            self._last[(source, address)] = when
            self._window.add(source, rssi, when)
        return latest

    def publish(self, now: float) -> None:
        settings = self.hub.settings
        model = self.hub.signal
        distances: dict[str, float] = {}
        rssi_by_proxy: dict[str, float] = {}
        for source, rssi in self._window.medians(now).items():
            name = self.hub.names.name(source)
            # raw signal, used by the automatic calibration
            if name not in rssi_by_proxy or rssi > rssi_by_proxy[name]:
                rssi_by_proxy[name] = rssi
            distance = model.distance(name, self.device, rssi) if model is not None else None
            if distance is None:
                distance = rssi_to_metres(
                    rssi + settings.offset(source), settings.ref_power, settings.attenuation
                )
            distance = round(distance, 2)
            if name not in distances or distance < distances[name]:
                distances[name] = distance
        self._on_distances(distances, rssi_by_proxy)


class Hub:
    """Listens to every advertisement once and feeds the trackers."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.settings = DistanceSettings()
        # automatic calibration from the floor plan (signal_model.py), if any
        self.signal: Any = None
        self.names = ProxyNames(hass)
        self._trackers: list[TargetTracker] = []
        self._unsubs: list[CALLBACK_TYPE] = []

    @callback
    def async_add(
        self,
        target: Target,
        on_distances: Callable[[dict[str, float], dict[str, float]], None],
        device: str | None = None,
    ) -> CALLBACK_TYPE:
        tracker = TargetTracker(self, target, on_distances, device)
        self._trackers.append(tracker)
        self._async_start()

        @callback
        def remove() -> None:
            if tracker in self._trackers:
                self._trackers.remove(tracker)
            if not self._trackers:
                self._async_stop()

        return remove

    @callback
    def _async_start(self) -> None:
        if self._unsubs or "bluetooth" not in self.hass.config.components:
            return
        self._unsubs.append(_register(self.hass, self._advertisement))
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._refresh, timedelta(seconds=REFRESH_SECONDS)
            )
        )

    @callback
    def _async_stop(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()

    @callback
    def _advertisement(self, service_info: Any, _change: Any) -> None:
        address = service_info.address
        manufacturer_data = service_info.manufacturer_data
        now = time.monotonic()
        for tracker in self._trackers:
            if tracker.matcher.matches(address, manufacturer_data):
                tracker.advertisement(address, now)

    @callback
    def _refresh(self, _now: Any = None) -> None:
        now = time.monotonic()
        for tracker in list(self._trackers):
            tracker.refresh(now)


def get_hub(hass: HomeAssistant) -> Hub:
    """The engine shared by every position sensor."""
    # pylint: disable-next=import-outside-toplevel
    from .const import DOMAIN

    data = hass.data.setdefault(DOMAIN, {})
    if (hub := data.get("hub")) is None:
        hub = data["hub"] = Hub(hass)
    return hub


def bermuda_distance_settings(hass: HomeAssistant) -> dict[str, Any] | None:
    """Reference power, attenuation and RSSI offsets calibrated in Bermuda."""
    entry = next(iter(hass.config_entries.async_entries("bermuda")), None)
    if entry is None:
        return None
    options = entry.options
    result: dict[str, Any] = {}
    try:
        if options.get("ref_power") is not None:
            result["ref_power"] = float(options["ref_power"])
        if options.get("attenuation"):
            result["attenuation"] = float(options["attenuation"])
    except (TypeError, ValueError):
        return None
    offsets = {}
    for address, value in (options.get("rssi_offsets") or {}).items():
        try:
            if float(value):
                offsets[str(address).lower()] = float(value)
        except (TypeError, ValueError):
            continue
    if offsets:
        result["rssi_offsets"] = offsets
    return result or None
