"""BLE Radar's own tracking engine (no Bermuda)."""
from __future__ import annotations

from datetime import timedelta
import time
from types import SimpleNamespace
from unittest.mock import patch

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from homeassistant.core import State
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
    mock_restore_cache,
)

from custom_components.ble_fingerprint.bluetooth_devices import Advert, classify
from custom_components.ble_fingerprint.const import DOMAIN
from custom_components.ble_fingerprint.tracking import (
    Matcher,
    RssiWindow,
    Target,
    bermuda_proxy_names,
    rssi_to_metres,
)

BUDS = bytes.fromhex("080302509bb581493e10")
MID = 0x1727
PATTERN = f"{MID:04x}:{BUDS.hex()}"
IRK = bytes.fromhex("0123456789abcdef0123456789abcdef")
CUCINA, SALOTTO = "AA:BB:CC:DD:EE:01", "AA:BB:CC:DD:EE:02"
ENTITY = "sensor.earbuds"


def rpa(irk: bytes, prand: bytes) -> str:
    """A resolvable private address made with `irk`."""
    encryptor = Cipher(algorithms.AES(irk), modes.ECB()).encryptor()
    hashed = (encryptor.update(bytes(13) + prand) + encryptor.finalize())[13:]
    return ":".join(f"{b:02X}" for b in prand + hashed)


def test_targets():
    assert Target.parse("address", "aa-bb-cc-dd-ee-ff").value == "AA:BB:CC:DD:EE:FF"
    assert Target.parse("address", "kitchen") is None
    assert Target.parse("ibeacon", "fda50693a4e24fb1afcfc6eb07647825_100_1").value.endswith("_100_1")
    assert Target.parse("irk", IRK.hex().upper()).value == IRK.hex()
    assert Target.parse("irk", "12") is None
    assert Target.parse("pattern", PATTERN.upper()).value == PATTERN
    assert Target.parse("pattern", "1727:zz") is None
    assert Target.parse("other", "x") is None
    # trackers saved by 2.6
    old = {"pattern": {"manufacturer_id": MID, "data": BUDS.hex()}}
    assert Target.from_tracker(old) == Target("pattern", PATTERN)


def test_pattern_with_only_the_start_of_the_data():
    # the earbuds keep only the first bytes of their data
    target = Target.parse("pattern", "1727:080302*")
    assert target is not None and target.value == "1727:080302*"
    matcher = Matcher(target)
    assert matcher.matches("41:97:11:1B:C9:D5", {MID: BUDS})
    assert matcher.matches("57:5A:4D:D9:54:74", {MID: bytes.fromhex("08030200000000000000")})
    assert not matcher.matches("57:5A:4D:D9:54:74", {MID: bytes.fromhex("0803")})
    assert not matcher.matches("57:5A:4D:D9:54:74", {0x0075: BUDS})
    # the exact data does not match other data
    assert not Matcher(Target.parse("pattern", PATTERN)).matches(
        "57:5A:4D:D9:54:74", {MID: bytes.fromhex("08030200000000000000")}
    )
    assert Target.parse("pattern", "1727:*") is None
    found = classify([Advert("57:5A:4D:D9:54:74", None, -60, 5, {MID: BUDS})], set(), {"1727:080302*"})
    assert found["devices"][0]["tracked"] is True


def test_matchers():
    assert Matcher(Target.parse("address", CUCINA)).matches(CUCINA.lower(), {})
    beacon = bytes([0x02, 0x15]) + bytes.fromhex("fda50693a4e24fb1afcfc6eb07647825") + b"\x00\x64\x00\x01\xc5"
    target = Target.parse("ibeacon", "FDA50693A4E24FB1AFCFC6EB07647825_100_1")
    assert Matcher(target).matches("5A:00:00:00:00:01", {0x004C: beacon})
    pattern = Matcher(Target.parse("pattern", PATTERN))
    assert pattern.matches("41:97:11:1B:C9:D5", {MID: BUDS})
    assert not pattern.matches("41:97:11:1B:C9:D5", {MID: BUDS[:-1]})

    phone = Matcher(Target.parse("irk", IRK.hex()))
    address = rpa(IRK, bytes([0x4A, 0x12, 0x34]))
    assert phone.matches(address, {})
    assert phone.matches(address, {})  # cached
    assert not phone.matches(rpa(bytes(16), bytes([0x4A, 0x12, 0x34])), {})
    assert not phone.matches(CUCINA, {})  # not a private address


def test_distances():
    assert round(rssi_to_metres(-55, -55, 3), 2) == 1.0
    assert round(rssi_to_metres(-85, -55, 3), 2) == 10.0
    window = RssiWindow()
    for second, rssi in ((0, -60), (5, -70), (10, -65)):
        window.add("a", rssi, second)
    assert window.medians(10) == {"a": -65}
    assert window.medians(25) == {"a": -67.5}  # the first sample left the window
    assert window.medians(31) == {"a": -65}  # only an older sample: the last one
    assert window.medians(41) == {}


def test_classify_manufacturer_data():
    adverts = [
        Advert("41:97:11:1B:C9:D5", None, -70, 200, {MID: BUDS}),
        Advert("4E:A2:00:2C:39:1A", "Redmi Buds 6 Play", -53, 2, {MID: BUDS}),
        Advert("5A:00:00:00:00:01", None, -60, 5, {0x0075: b"\x01\x02"}),
        Advert("6B:00:00:00:00:02", None, -61, 5, {0x004C: b"\x10\x05"}),
    ]
    # data seen with more addresses first, also data seen with one address only
    assert [d["id"] for d in classify(adverts, set())["devices"]] == [PATTERN, "0075:0102"]
    result = classify(adverts, set(), {PATTERN})
    other, buds = result["devices"]  # already tracked: last
    assert buds["kind"] == "pattern" and buds["id"] == PATTERN and buds["name"] == "Redmi Buds 6 Play"
    assert buds["addresses"] == 2 and buds["tracked"] is True
    assert other["id"] == "0075:0102" and other["addresses"] == 1 and other["tracked"] is False
    # only the Apple device is left: it needs an IRK
    assert result["private"] == 1


async def test_proxy_names(hass):
    registry = er.async_get(hass)
    # maps recorded with Bermuda keep its names
    registry.async_get_or_create(
        "sensor", "bermuda", f"phone_{CUCINA.lower()}_range",
        suggested_object_id="phone_distance_to_cucina",
    )
    assert bermuda_proxy_names(hass) == {CUCINA.lower(): "cucina"}


async def _setup(hass, target=PATTERN, kind="pattern", keep_last=True):
    # proxy "Salotto" named after its device, "cucina" after a Bermuda sensor
    entry_bt = MockConfigEntry(domain="esphome")
    entry_bt.add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry_bt.entry_id, connections={(dr.CONNECTION_BLUETOOTH, SALOTTO)},
        name="Salotto",
    )
    er.async_get(hass).async_get_or_create(
        "sensor", "bermuda", f"phone_{CUCINA.lower()}_range",
        suggested_object_id="phone_distance_to_cucina",
    )
    hass.config.components.add("bluetooth")
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, title="BLE Radar",
        options={"confirmation_seconds": 0, "trackers": [
            {"id": "b1", "name": "Earbuds", "target": {"kind": kind, "value": target}, "keep_last": keep_last},
        ]},
    )
    entry.add_to_hass(hass)
    handlers = []
    with patch(
        "custom_components.ble_fingerprint.tracking._register",
        side_effect=lambda _hass, handler: handlers.append(handler) or (lambda: None),
    ), patch("custom_components.ble_fingerprint.tracking._scanner_name", return_value=None):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    rooms = hass.data[DOMAIN]["map"].rooms
    rooms["Cucina"] = {"p0": {"distances": {"cucina": 1.0, "salotto": 6.0}, "coords": {"x": 1, "y": 1}}}
    rooms["Salotto"] = {"p0": {"distances": {"cucina": 6.0, "salotto": 1.0}, "coords": {"x": 9, "y": 1}}}
    return handlers


class Radio:
    """What each scanner heard last, per address."""

    def __init__(self):
        self.heard: dict[str, list[tuple[str, float, float]]] = {}
        self.clock = 0.0

    def hear(self, address, **rssi):
        # the scanners' clock is the monotonic clock (frozen in the tests)
        self.clock = max(self.clock + 0.001, time.monotonic())
        self.heard[address] = [(source, value, self.clock) for source, value in rssi.items()]

    def samples(self, _hass, address):
        return self.heard.get(address, [])


async def _advertise(hass, handler, radio, address, data=BUDS, **rssi):
    radio.hear(address, **{CUCINA if k == "cucina" else SALOTTO: v for k, v in rssi.items()})
    with patch("custom_components.ble_fingerprint.tracking._scanner_samples", side_effect=radio.samples):
        handler(SimpleNamespace(address=address, manufacturer_data={MID: data}), None)
        await hass.async_block_till_done()


async def test_engine_follows_rotating_addresses_and_keeps_last_position(hass, freezer):
    [handler] = await _setup(hass)
    radio = Radio()
    await _advertise(hass, handler, radio, "41:97:11:1B:C9:D5", cucina=-55.0, salotto=-78.0)
    await _advertise(hass, handler, radio, "41:97:11:1B:C9:D5", BUDS[:-1], cucina=-90.0)  # ignored
    state = hass.states.get(ENTITY)
    assert state.state == "Cucina" and state.attributes["status"] == "ok"
    assert state.attributes["proxies"] == 2 and state.attributes["stale"] is False

    # in the living room, with a new address
    freezer.tick(timedelta(seconds=40))
    await _advertise(hass, handler, radio, "4E:A2:00:2C:39:1A", cucina=-78.0, salotto=-55.0)
    assert hass.states.get(ENTITY).state == "Salotto"

    # no longer heard: the last position stays, marked as old
    with patch("custom_components.ble_fingerprint.tracking._scanner_samples", side_effect=radio.samples):
        for _ in range(8):
            freezer.tick(timedelta(seconds=15))
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()
    state = hass.states.get(ENTITY)
    assert state.state == "Salotto"
    assert state.attributes["stale"] is True and state.attributes["status"] == "no_distances"


async def test_same_data_keeps_being_heard(hass, freezer):
    """Home Assistant calls back only once while the data does not change."""
    [handler] = await _setup(hass)
    radio = Radio()
    address = "41:97:11:1B:C9:D5"
    await _advertise(hass, handler, radio, address, cucina=-55.0, salotto=-78.0)
    assert hass.states.get(ENTITY).state == "Cucina"
    # minutes later, no new callback, but the scanners keep hearing it: now
    # closer to the living room
    with patch("custom_components.ble_fingerprint.tracking._scanner_samples", side_effect=radio.samples):
        for _ in range(12):
            freezer.tick(timedelta(seconds=15))
            radio.hear(address, **{CUCINA: -78.0, SALOTTO: -55.0})
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()
    state = hass.states.get(ENTITY)
    assert state.state == "Salotto" and state.attributes["stale"] is False


async def test_phone_with_irk(hass, freezer):
    [handler] = await _setup(hass, IRK.hex(), "irk", keep_last=False)
    radio = Radio()
    address = rpa(IRK, bytes([0x55, 0x66, 0x77]))
    await _advertise(hass, handler, radio, address, cucina=-78.0, salotto=-55.0)
    assert hass.states.get(ENTITY).state == "Salotto"
    # another phone: ignored
    await _advertise(hass, handler, radio, rpa(bytes(16), bytes([0x55, 0x66, 0x78])), cucina=-50.0, salotto=-90.0)
    assert hass.states.get(ENTITY).state == "Salotto"
    with patch("custom_components.ble_fingerprint.tracking._scanner_samples", side_effect=radio.samples):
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


async def test_save_and_convert_trackers(hass, hass_ws_client):
    # a phone tracked through Bermuda + Private BLE Device
    pble = MockConfigEntry(domain="private_ble_device", data={"irk": IRK.hex()})
    pble.add_to_hass(hass)
    phone = dr.async_get(hass).async_get_or_create(
        config_entry_id=pble.entry_id, identifiers={("private_ble_device", IRK.hex())}, name="Phone",
    )
    entry = MockConfigEntry(domain=DOMAIN, version=3, title="BLE Radar", options={"trackers": [
        {"id": "t1", "name": "Phone position", "device_id": phone.id, "sensors": []},
    ]})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = await hass_ws_client(hass)

    async def ws(command, **data):
        await client.send_json_auto_id({"type": f"ble_fingerprint/{command}", **data})
        return await client.receive_json()

    resp = await ws("convert_tracker", tracker="t1")
    assert resp["result"] == {"target": {"kind": "irk", "value": IRK.hex()}}
    await hass.async_block_till_done()
    [tracker] = entry.options["trackers"]
    assert tracker["id"] == "t1" and tracker["device_id"] is None
    assert tracker["target"] == {"kind": "irk", "value": IRK.hex()}

    resp = await ws("save_trackers", trackers=[
        {"id": "t1", "name": "Phone position", "target": tracker["target"], "keep_last": True},
        {"name": "Earbuds", "target": {"kind": "pattern", "value": PATTERN.upper()}},
    ])
    assert resp["success"], resp
    await hass.async_block_till_done()
    first, second = entry.options["trackers"]
    assert first["id"] == "t1" and first["keep_last"] is True
    assert second["target"] == {"kind": "pattern", "value": PATTERN}
    info = (await ws("config"))["result"]["trackers"]
    assert info[1]["target"] == {"kind": "pattern", "value": PATTERN}

    resp = await ws("save_trackers", trackers=[{"name": "X", "target": {"kind": "irk", "value": "12"}}])
    assert resp["error"]["code"] == "invalid_target"


async def test_proxy_names_like_shelly(hass):
    """Shelly proxies scan with a Bluetooth MAC two units after their Wi-Fi MAC."""
    from custom_components.ble_fingerprint.tracking import ProxyNames

    entry = MockConfigEntry(domain="shelly")
    entry.add_to_hass(hass)
    registry = dr.async_get(hass)
    # the "Bluetooth" entry of the scanner, named with its MAC
    registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        connections={(dr.CONNECTION_BLUETOOTH, "CC:8D:A2:63:89:A6")},
        name="Cucina (CC:8D:A2:63:89:A6)",
    )
    # Bermuda's sensor of another proxy, keyed by its Wi-Fi MAC
    er.async_get(hass).async_get_or_create(
        "sensor", "bermuda", "phone_cc:8d:a2:41:72:28_range",
        suggested_object_id="phone_distance_to_corridoio_1",
    )
    hass.data.setdefault(DOMAIN, {})["map"] = SimpleNamespace(data={}, async_save_quietly=_noop)
    names = ProxyNames(hass)
    with patch("custom_components.ble_fingerprint.tracking._scanner_name", return_value=None):
        assert names.name("CC:8D:A2:63:89:A6") == "cucina"  # device name without the MAC
        assert names.name("CC:8D:A2:41:72:2A") == "corridoio_1"  # Bermuda, Wi-Fi MAC nearby
        assert names.name("11:22:33:44:55:66") == "11:22:33:44:55:66"
    stored = hass.data[DOMAIN]["map"].data["proxy_names"]
    assert stored["cc:8d:a2:41:72:2a"] == "corridoio_1"

    # Bermuda removed: the remembered name stays
    er.async_get(hass).async_remove("sensor.phone_distance_to_corridoio_1")
    names = ProxyNames(hass)
    with patch("custom_components.ble_fingerprint.tracking._scanner_name", return_value=None):
        assert names.name("CC:8D:A2:41:72:2A") == "corridoio_1"


async def _noop():
    return None


async def test_bermuda_calibration_taken_over(hass):
    """The engine starts with the reference power and offsets set in Bermuda."""
    MockConfigEntry(
        domain="bermuda",
        options={"ref_power": -74.0, "attenuation": 2.5, "rssi_offsets": {"cc:8d:a2:63:89:a4": 6, "x": 0}},
    ).add_to_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, version=3, title="BLE Radar",
        options={"trackers": [], "ref_power": -55.0, "attenuation": 3.0},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.options["ref_power"] == -74.0 and entry.options["attenuation"] == 2.5
    assert entry.options["rssi_offsets"] == {"cc:8d:a2:63:89:a4": 6.0}
    settings = hass.data[DOMAIN]["hub"].settings
    assert settings.ref_power == -74.0
    # Shelly: Bermuda's offset is keyed by the Wi-Fi MAC, the scanner uses the Bluetooth one
    assert settings.offset("CC:8D:A2:63:89:A6") == 6.0 and settings.offset("11:22:33:44:55:66") == 0.0

    # taken once: later changes in BLE Radar's options stay
    hass.config_entries.async_update_entry(entry, options={**entry.options, "ref_power": -70.0})
    await hass.async_block_till_done()
    assert entry.options["ref_power"] == -70.0


async def test_points_record_the_signal(hass, freezer):
    [handler] = await _setup(hass)
    radio = Radio()
    await _advertise(hass, handler, radio, "41:97:11:1B:C9:D5", cucina=-60.0, salotto=-75.0)
    await hass.services.async_call(DOMAIN, "record_vertex", {
        "entity_id": ENTITY, "room": "Cucina", "vertex_id": "p1", "x": 2, "y": 1, "duration": 0,
    }, blocking=True)
    vertex = hass.data[DOMAIN]["map"].rooms["Cucina"]["p1"]
    assert vertex["rssi"] == {"b1": {"cucina": -60.0, "salotto": -75.0}}
    assert vertex["device"] == "b1" and set(vertex["distances"]) == {"cucina", "salotto"}
