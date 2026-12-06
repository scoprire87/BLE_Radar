"""Automatic signal calibration from the floor plan."""
from __future__ import annotations

import math
import random
from types import SimpleNamespace

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ble_fingerprint.const import DOMAIN
from custom_components.ble_fingerprint.fingerprint import model_distances, rooms_for_device
from custom_components.ble_fingerprint.signal_model import (
    Observation,
    SignalModel,
    fit,
    observations,
)

TRUE = {"cucina": -62.0, "salotto": -58.0, "studio": -70.0}
N = 2.8
SCALE = 50.0  # pixels per metre
PROXIES = {"cucina": (100, 100), "salotto": (600, 100), "studio": (350, 450)}


def _rssi(proxy, x, y, offset=0.0, noise=0.0):
    floor_m = math.hypot(x - PROXIES[proxy][0], y - PROXIES[proxy][1]) / SCALE
    distance = math.hypot(floor_m, 0.5)
    return TRUE[proxy] + offset - 10 * N * math.log10(distance) + noise


def test_fit_recovers_the_model():
    rng = random.Random(3)
    data = []
    for _ in range(30):
        for proxy, a in TRUE.items():
            for device, offset in (("ale", 0.0), ("gaia", -6.0)):
                d = rng.uniform(0.7, 9)
                rssi = a + offset - 10 * N * math.log10(d) + rng.gauss(0, 2)
                if rng.random() < 0.05:
                    rssi -= 15  # someone between phone and proxy
                data.append(Observation(device, proxy, rssi, d))
    model = fit(data)
    assert abs(model.attenuation - N) < 0.2
    # the reference device (B = 0) is the one with most points: compare as Ale
    ale = model.devices["ale"]
    assert all(abs(model.proxies[p] + ale - a) < 1.5 for p, a in TRUE.items())
    assert abs(model.devices["gaia"] - ale + 6) < 1.0
    assert model.error_m < 1.0
    assert fit(data[:5]) is None  # not enough
    # roundtrip
    assert SignalModel.from_dict(model.as_dict()).proxies.keys() == model.proxies.keys()


def test_proxy_heard_at_few_points_is_left_out():
    data = [
        Observation("ale", proxy, TRUE[proxy] - 10 * N * math.log10(d), d)
        for proxy in TRUE for d in (1, 2, 3, 5, 8)
    ]
    # a proxy heard at two points only: not enough for its signal at 1 m
    data += [Observation("ale", "tenda", -70.0, 2.0), Observation("ale", "tenda", -80.0, 6.0)]
    model = fit(data)
    assert model is not None and "tenda" not in model.proxies
    assert model.distance("tenda", "ale", -70.0) is None


def _map(points):
    rooms = {"Casa": {}}
    for i, (x, y) in enumerate(points):
        rooms["Casa"][f"p{i}"] = {
            "floor": "f1", "coords": {"x": x, "y": y}, "device": "ale",
            "distances": {"cucina": 1.0},
            "rssi": {"ale": {p: round(_rssi(p, x, y), 1) for p in TRUE}},
        }
    rooms["Casa"]["old"] = {"floor": "f1", "coords": {"x": 1, "y": 1}, "distances": {"cucina": 1.0}}
    proxies = {p: {"floor": "f1", "x": x, "y": y} for p, (x, y) in PROXIES.items()}
    return SimpleNamespace(
        rooms=rooms, proxies=proxies,
        floor_scale=lambda floor: SCALE if floor == "f1" else None,
        data={},
    )


GRID = [(x, y) for x in (150, 300, 450, 550) for y in (150, 300, 420)]


def test_observations_and_true_distances():
    found, info = observations(_map(GRID))
    assert info["points"] == len(GRID) and info["points_without_rssi"] == 1
    assert info["placed_proxies"] == 3 and info["floors_without_scale"] == []
    assert len(found) == 3 * len(GRID)
    model = fit(found)
    assert abs(model.attenuation - N) < 0.05
    assert all(abs(model.proxies[p] - a) < 0.5 for p, a in TRUE.items())


def test_points_seen_with_the_model():
    store = _map(GRID)
    model = fit(observations(store)[0])
    vertex = store.rooms["Casa"]["p0"]
    x, y = GRID[0]
    true = math.hypot(math.hypot(x - 100, y - 100) / SCALE, 0.5)
    assert abs(model_distances(vertex, "gaia", model)["cucina"] - true) < 0.1
    view, _ = rooms_for_device(store.rooms, "gaia", 3.0, model)
    assert abs(view["Casa"]["p0"]["distances"]["cucina"] - true) < 0.1  # not scaled by 3
    assert view["Casa"]["old"]["distances"] == {"cucina": 3.0}  # no signal: as before


async def test_calibration_follows_the_map(hass, hass_ws_client):
    entry = MockConfigEntry(domain=DOMAIN, version=3, title="BLE Radar", options={"trackers": []})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    map_store = hass.data[DOMAIN]["map"]
    hub = hass.data[DOMAIN]["hub"]
    client = await hass_ws_client(hass)

    async def ws(command, **data):
        await client.send_json_auto_id({"type": f"ble_fingerprint/{command}", **data})
        return await client.receive_json()

    status = (await ws("signal"))["result"]
    assert status["model"] is None and status["points"] == 0

    fake = _map(GRID)
    map_store.floors["f1"] = {"name": "Ground", "scale": SCALE}
    map_store.proxies.update(fake.proxies)
    map_store.rooms.update(fake.rooms)
    await map_store.async_save()
    assert hub.signal is not None and abs(hub.signal.attenuation - N) < 0.05
    assert map_store.data["signal"]["points"] == len(GRID)
    status = (await ws("signal"))["result"]
    assert status["enabled"] and status["model"]["proxies"].keys() == TRUE.keys()
    assert status["observations_by_proxy"]["cucina"] == len(GRID)

    # it can be turned off, and the model is kept for the page
    resp = await ws("signal_enable", enabled=False)
    assert resp["success"]
    assert hub.signal is None and map_store.data["signal"]
    await ws("signal_enable", enabled=True)
    assert hub.signal is not None

    # the scale removed: not enough data any more
    map_store.floors["f1"]["scale"] = None
    await map_store.async_save()
    assert hub.signal is None and "signal" not in map_store.data
    assert (await ws("signal"))["result"]["floors_without_scale"] == ["f1"]
