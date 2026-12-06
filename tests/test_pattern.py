"""Devices recognised by their manufacturer data; last known position."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.ble_fingerprint.bluetooth_devices import Advert, classify
from custom_components.ble_fingerprint.const import DOMAIN
from custom_components.ble_fingerprint.pattern import (
    Pattern,
    RssiWindow,
    bermuda_proxy_names,
    rssi_to_metres,
)

BUDS = bytes.fromhex("080302509bb581493e10")
MID = 0x1727
PATTERN = {"manufacturer_id": MID, "data": BUDS.hex()}
CUCINA, SALOTTO = "AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"
ENTITY = "sensor.earbuds"


def test_pattern_and_distances():
    pattern = Pattern.from_config(PATTERN)
    assert pattern.matches({MID: BUDS}) and not pattern.matches({MID: BUDS + b"\x00"})
    assert Pattern.from_config({"manufacturer_id": "x"}) is None
    assert round(rssi_to_metres(-55, -55, 3), 2) == 1.0
    assert round(rssi_to_metres(-85, -55, 3), 2) == 10.0

    window = RssiWindow()
    for second, rssi in ((0, -60), (5, -70), (10, -65)):
        window.add("a", rssi, second)
    assert window.medians(10) == {"a": -65}
    assert window.medians(41) == {}  # not heard for more than 30 s


def test_classify_manufacturer_data():
    adverts = [
        # the same earbuds under two rotating addresses
        Advert("41:97:11:1B:C9:D5", None, -70, 200, {MID: BUDS}),
        Advert("4E:A2:00:2C:39:1A", "Redmi Buds 6 Play", -53, 2, {MID: BUDS}),
        # a phone: private address, data changing with the address
        Advert("5A:00:00:00:00:01", None, -60, 5, {0x0075: b"\x01\x02"}),
        Advert("6B:00:00:00:00:02", None, -61, 5, {0x004C: b"\x10\x05"}),
    ]
    result = classify(adverts, set(), {f"{MID:04x}:{BUDS.hex()}"})
    [buds] = result["devices"]
    assert buds["kind"] == "pattern" and buds["name"] == "Redmi Buds 6 Play"
    assert buds["addresses"] == 2 and buds["rssi"] == -53 and buds["tracked"] is True
    assert (buds["manufacturer_id"], buds["data"]) == (MID, BUDS.hex())
    assert result["private"] == 2


async def test_bermuda_proxy_names(hass):
    registry = er.async_get(hass)
    registry.async_get_or_create(
        "sensor", "bermuda", f"phone_{CUCINA.lower()}_range",
        suggested_object_id="phone_distance_to_cucina",
    )
    registry.async_get_or_create(
        "sensor", "bermuda", f"phone_{CUCINA.lower()}_range_raw",
        suggested_object_id="phone_unfiltered_distance_to_cucina",
    )
    assert bermuda_proxy_names(hass) == {CUCINA.lower(): "cucina"}


async def _setup(hass, keep_last=True):
    registry = er.async_get(hass)
    for address, proxy in ((CUCINA, "cucina"), (SALOTTO, "salotto")):
        registry.async_get_or_create(
            "sensor", "bermuda", f"phone_{address.lower()}_range",
            suggested_object_id=f"phone_distance_to_{proxy}",
        )
    hass.config.components.add("bluetooth")
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, title="BLE Radar",
        options={"confirmation_seconds": 0, "trackers": [
            {"id": "b1", "name": "Earbuds", "pattern": PATTERN, "keep_last": keep_last},
        ]},
    )
    entry.add_to_hass(hass)
    handlers = []
    rssi: dict[str, list] = {}
    with patch(
        "custom_components.ble_fingerprint.pattern._register",
        side_effect=lambda _hass, mid, handler: handlers.append((mid, handler)) or (lambda: None),
    ), patch(
        "custom_components.ble_fingerprint.pattern._scanner_rssi",
        side_effect=lambda _hass, address: rssi.get(address, []),
    ), patch(
        "custom_components.ble_fingerprint.pattern._scanner_name", return_value=None,
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry, handlers, rssi


def _advert(address, data=BUDS):
    return SimpleNamespace(address=address, manufacturer_data={MID: data})


async def test_pattern_tracker_and_last_position(hass, freezer):
    _, handlers, rssi = await _setup(hass)
    [(mid, handler)] = handlers
    assert mid == MID
    rooms = hass.data[DOMAIN]["map"].rooms
    rooms["Cucina"] = {"p0": {"distances": {"cucina": 1.0, "salotto": 6.0}, "coords": {"x": 1, "y": 1}}}
    rooms["Salotto"] = {"p0": {"distances": {"cucina": 6.0, "salotto": 1.0}, "coords": {"x": 9, "y": 1}}}

    # the earbuds near the kitchen, under a first address
    rssi["41:97:11:1B:C9:D5"] = [(CUCINA, -55.0), (SALOTTO, -78.0)]
    with patch(
        "custom_components.ble_fingerprint.pattern._scanner_rssi",
        side_effect=lambda _hass, address: rssi.get(address, []),
    ):
        handler(_advert("41:97:11:1B:C9:D5"), None)
        handler(_advert("41:97:11:1B:C9:D5", BUDS[:-1]), None)  # other device: ignored
        await hass.async_block_till_done()
        state = hass.states.get(ENTITY)
        assert state.state == "Cucina" and state.attributes["status"] == "ok"
        assert state.attributes["proxies"] == 2 and state.attributes["stale"] is False
        assert state.attributes["last_seen"]

        # in the living room, with a new address
        freezer.tick(timedelta(seconds=40))
        rssi["4E:A2:00:2C:39:1A"] = [(CUCINA, -78.0), (SALOTTO, -55.0)]
        handler(_advert("4E:A2:00:2C:39:1A"), None)
        await hass.async_block_till_done()
        assert hass.states.get(ENTITY).state == "Salotto"

    # no longer heard (case closed, under the sofa): the last position stays
    # 30 s before the scanners are dropped, then the unknown timeout (60 s)
    for _ in range(8):
        freezer.tick(timedelta(seconds=15))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
    state = hass.states.get(ENTITY)
    assert state.state == "Salotto"
    assert state.attributes["stale"] is True and state.attributes["status"] == "no_distances"


async def test_without_last_position_it_becomes_unknown(hass, freezer):
    _, handlers, rssi = await _setup(hass, keep_last=False)
    [(_, handler)] = handlers
    hass.data[DOMAIN]["map"].rooms["Cucina"] = {
        "p0": {"distances": {"cucina": 1.0, "salotto": 6.0}, "coords": {"x": 1, "y": 1}}
    }
    rssi["41:97:11:1B:C9:D5"] = [(CUCINA, -55.0), (SALOTTO, -78.0)]
    with patch(
        "custom_components.ble_fingerprint.pattern._scanner_rssi",
        side_effect=lambda _hass, address: rssi.get(address, []),
    ):
        handler(_advert("41:97:11:1B:C9:D5"), None)
        await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "Cucina"
    # 30 s before the scanners are dropped, then the unknown timeout (60 s)
    for _ in range(8):
        freezer.tick(timedelta(seconds=15))
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
    assert hass.states.get(ENTITY).state == "unknown"


async def test_last_position_restored_after_restart(hass):
    mock_restore_cache(hass, [State(ENTITY, "Salotto", {"x": 9, "y": 1, "floor": "f1", "status": "ok"})])
    await _setup(hass)
    state = hass.states.get(ENTITY)
    assert state.state == "Salotto"
    assert state.attributes["stale"] is True and state.attributes["x"] == 9


async def test_save_pattern_tracker_from_the_page(hass, hass_ws_client):
    entry = MockConfigEntry(domain=DOMAIN, version=3, title="BLE Radar", options={"trackers": []})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)

    async def ws(command, **data):
        await client.send_json_auto_id({"type": f"ble_fingerprint/{command}", **data})
        return await client.receive_json()

    resp = await ws("save_trackers", trackers=[
        {"name": "Earbuds", "pattern": {"manufacturer_id": MID, "data": BUDS.hex().upper()}, "keep_last": True},
    ])
    assert resp["success"], resp
    await hass.async_block_till_done()
    [tracker] = entry.options["trackers"]
    assert tracker["pattern"] == PATTERN and tracker["keep_last"] is True
    info = (await ws("config"))["result"]["trackers"][0]
    assert info["pattern"] == PATTERN and info["keep_last"] is True

    resp = await ws("save_trackers", trackers=[
        {"name": "Earbuds", "pattern": {"manufacturer_id": MID, "data": "xyz"}},
    ])
    assert not resp["success"]
