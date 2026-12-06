"""Find nearby Bluetooth devices that BLE Radar can track.

* **iBeacon**: a fixed identifier (UUID, major, minor), for example the
  *BLE Transmitter* sensor of the Home Assistant Android app, or a tag,
  whatever MAC it uses (``<uuid>_<major>_<minor>``).
* **Fixed address**: devices that keep the same MAC (many tags, watches,
  bands).
* **Manufacturer data**: devices with a changing address that always send the
  same manufacturer data (some earbuds).
* **Phones with a private address** (iPhone, most Android phones) change MAC
  every few minutes: they can only be followed with their IRK.

Random non-resolvable addresses (beacons of PCs, phones, ...) also change, so
they are not offered as fixed addresses.
"""
from __future__ import annotations

import base64
import binascii
import re
import time
from dataclasses import dataclass
from typing import Any

from homeassistant.core import HomeAssistant

APPLE = 0x004C
# Seconds since the last advertisement for a device to be "nearby"
NEARBY_SECONDS = 300

MANUFACTURERS = {
    0x0006: "Microsoft",
    0x004C: "Apple",
    0x0059: "Nordic",
    0x0075: "Samsung",
    0x0087: "Garmin",
    0x00E0: "Google",
    0x012D: "Sony",
    0x0157: "Huami / Amazfit",
    0x027D: "Huawei",
    0x038F: "Xiaomi",
    0x0499: "Ruuvi",
    0x05A7: "Sonos",
    0x0822: "Bose",
}

KIND_IBEACON = "ibeacon"
KIND_ADDRESS = "address"
KIND_PRIVATE = "private"
# a device with a changing address but always the same manufacturer data,
# tracked by BLE Radar itself (see pattern.py)
KIND_PATTERN = "pattern"



@dataclass
class Advert:
    """What a scanner heard from one address."""

    address: str
    name: str | None
    rssi: int
    age: float  # seconds since last heard
    manufacturer_data: dict[int, bytes]


def ibeacon_id(manufacturer_data: dict[int, bytes]) -> tuple[str, str, int, int] | None:
    """Bermuda id, UUID, major and minor of an iBeacon advertisement."""
    data = manufacturer_data.get(APPLE)
    if not data or len(data) < 22 or data[0] != 0x02 or data[1] != 0x15:
        return None
    uuid = data[2:18].hex()
    major = int.from_bytes(data[18:20], "big")
    minor = int.from_bytes(data[20:22], "big")
    pretty = f"{uuid[:8]}-{uuid[8:12]}-{uuid[12:16]}-{uuid[16:20]}-{uuid[20:]}"
    return f"{uuid}_{major}_{minor}".upper(), pretty, major, minor


def is_private_address(address: str) -> bool:
    """Resolvable private address: the two top bits are 01 (it rotates)."""
    try:
        return int(address[:2], 16) >> 6 == 0b01
    except ValueError:
        return False


def is_changing_address(address: str) -> bool:
    """Address that changes: resolvable private, or random non-resolvable.

    A non-resolvable random address has the two top bits 00. A public (OUI)
    address can start the same way, but never has the "locally administered"
    or "group" bit set: with one of them set it is surely random.
    """
    try:
        first = int(address[:2], 16)
    except ValueError:
        return False
    return first >> 6 == 0b01 or (first >> 6 == 0b00 and bool(first & 0b11))


def pattern_id(manufacturer_id: int, data: bytes) -> str:
    return f"{manufacturer_id:04x}:{data.hex()}"


def _pattern_tracked(key: str, tracked: set[str]) -> bool:
    """Data already followed, also by a target with only its start ("...*")."""
    return key in tracked or any(
        t.endswith("*") and key.startswith(t[:-1]) for t in tracked
    )


def classify(
    adverts: list[Advert], tracked: set[str], tracked_patterns: set[str] | None = None
) -> dict[str, Any]:
    """Nearby devices that can be tracked, closest first.

    Devices with a changing address need an IRK, unless they always send the
    same manufacturer data: such data is offered as a "pattern" (the more
    addresses it was seen with, the surer it does not change); the other
    devices with a changing address are only counted.
    """
    found: dict[str, dict[str, Any]] = {}
    private: set[str] = set()
    covered: set[str] = set()  # changing addresses offered as a pattern
    # manufacturer data of private addresses: addresses, best advert
    patterns: dict[tuple[int, bytes], tuple[set[str], Advert]] = {}
    for advert in adverts:
        if advert.age > NEARBY_SECONDS:
            continue
        address = advert.address.upper()
        manufacturer = next(
            (MANUFACTURERS[m] for m in advert.manufacturer_data if m in MANUFACTURERS),
            None,
        )
        beacon = ibeacon_id(advert.manufacturer_data)
        if beacon is not None:
            key, uuid, major, minor = beacon
            item = {
                "kind": KIND_IBEACON,
                "id": key,
                "name": advert.name or "iBeacon",
                "detail": f"{uuid} · {major} / {minor}",
            }
        elif is_changing_address(address):
            private.add(address)
            for manufacturer_id, data in advert.manufacturer_data.items():
                if manufacturer_id == APPLE or not data:
                    continue  # Apple's data changes with the address
                addresses, best = patterns.get((manufacturer_id, data), (set(), advert))
                addresses.add(address)
                if advert.rssi > best.rssi or (advert.name and not best.name):
                    best = advert
                patterns[(manufacturer_id, data)] = (addresses, best)
            continue
        else:
            key = address
            item = {
                "kind": KIND_ADDRESS,
                "id": address,
                "name": advert.name or manufacturer or address,
                "detail": " · ".join(x for x in (address, manufacturer) if x),
            }
        item.update(rssi=advert.rssi, age=round(advert.age), tracked=key in tracked)
        if key not in found or advert.rssi > found[key]["rssi"]:
            found[key] = item
    for (manufacturer_id, data), (addresses, best) in patterns.items():
        key = pattern_id(manufacturer_id, data)
        manufacturer = MANUFACTURERS.get(manufacturer_id, f"0x{manufacturer_id:04X}")
        found[key] = {
            "kind": KIND_PATTERN,
            "id": key,
            "manufacturer_id": manufacturer_id,
            "data": data.hex(),
            "name": best.name or manufacturer,
            "detail": f"{manufacturer} · {data.hex().upper()}",
            "addresses": len(addresses),
            "rssi": best.rssi,
            "age": round(best.age),
            "tracked": _pattern_tracked(key, tracked_patterns or set()),
        }
        covered |= addresses
    devices = sorted(
        found.values(),
        key=lambda d: (
            d["tracked"], d["kind"] != KIND_IBEACON, -d.get("addresses", 1), -d["rssi"]
        ),
    )
    return {"devices": devices, "private": len(private - covered)}


# ---------------------------------------------------------------------------
# Home Assistant side
# ---------------------------------------------------------------------------


def nearby(hass: HomeAssistant, tracked: set[str]) -> dict[str, Any]:
    """Nearby devices heard by Home Assistant's Bluetooth scanners.

    `tracked`: target values already followed by BLE Radar.
    """
    result: dict[str, Any] = {
        "bluetooth": "bluetooth" in hass.config.components,
        "devices": [],
        "private": 0,
    }
    if not result["bluetooth"]:
        return result
    now = time.monotonic()
    adverts = [
        Advert(
            address=info.address,
            name=info.name if info.name and info.name != info.address else None,
            rssi=info.rssi,
            age=max(0.0, now - info.time),
            manufacturer_data=dict(info.manufacturer_data),
        )
        for info in _service_infos(hass)
    ]
    result.update(classify(adverts, tracked, tracked))
    return result


def _service_infos(hass: HomeAssistant) -> list[Any]:
    """Latest advertisement of every address heard by the scanners."""
    # pylint: disable-next=import-outside-toplevel
    from homeassistant.components import bluetooth

    return list(bluetooth.async_discovered_service_info(hass, connectable=False))


def normalize_irk(irk: str) -> str | None:
    """IRK as 32 hex digits, from hex (with or without separators) or base64."""
    text = irk.strip().removeprefix("irk:")
    if text.endswith("="):
        try:
            # base64 IRKs (as exported by Apple) are in reversed byte order
            raw = bytes(reversed(base64.b64decode(text)))
        except binascii.Error:
            return None
    else:
        text = re.sub(r"[\s:\-]", "", text)
        try:
            raw = binascii.unhexlify(text)
        except binascii.Error:
            return None
    return raw.hex() if len(raw) == 16 else None
