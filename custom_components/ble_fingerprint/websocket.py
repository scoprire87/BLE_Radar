"""API WebSocket per la pagina laterale e la card."""
from __future__ import annotations

import math
import re
import secrets
from typing import Any

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)

from .const import (
    CONF_DEVICE,
    CONF_KEEP_LAST,
    CONF_NAME,
    CONF_TARGET,
    CONF_SENSORS,
    CONF_TRACKERS,
    DOMAIN,
    GUIDED_CORNER_INSET_M,
    TRACKER_ID,
    TRACKER_UNIQUE_ID,
)
from .bluetooth_devices import nearby
from .fingerprint import proxy_key, recorded_by
from .tracking import KIND_ADDRESS, KIND_IBEACON, KIND_IRK, KINDS, Target
from .geometry import (
    guided_points,
    nearest_point_on_polygon,
    point_in_polygon,
    polygon_centroid,
)
from .mapstore import get_map_store

BERMUDA_DOMAIN = "bermuda"

_POINT = vol.All(
    vol.ExactSequence([vol.Coerce(float), vol.Coerce(float)]),
    lambda p: [round(p[0], 1), round(p[1], 1)],
)
_NAME = vol.All(cv.string, vol.Strip, vol.Length(min=1, max=60))
_TARGET = vol.Schema(
    {
        vol.Required("kind"): vol.In(KINDS),
        vol.Required("value"): vol.All(cv.string, vol.Length(min=1, max=120)),
    }
)


@callback
def async_setup_websocket(hass: HomeAssistant) -> None:
    """Registra i comandi WebSocket."""
    for command in (
        ws_get_config,
        ws_get_floor_image,
        ws_save_floor,
        ws_delete_floor,
        ws_save_zone,
        ws_delete_zone,
        ws_set_proxy,
        ws_get_devices,
        ws_save_trackers,
        ws_guided_points,
        ws_nearby,
        ws_convert_tracker,
        ws_signal,
        ws_signal_enable,
        ws_fit_floor,
        ws_fix_points,
        ws_clear_points,
    ):
        websocket_api.async_register_command(hass, command)


def _entries(hass: HomeAssistant):
    return hass.config_entries.async_entries(DOMAIN)


def _trackers_info(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Dispositivi tracciati con il relativo sensore di posizione."""
    entities = hass.data.get(DOMAIN, {}).get("entities", {})
    result = []
    for entry in _entries(hass):
        for tracker in entry.options.get(CONF_TRACKERS) or []:
            sensor = entities.get(tracker.get(TRACKER_ID))
            result.append(
                {
                    "id": tracker.get(TRACKER_ID),
                    "name": tracker.get(CONF_NAME),
                    "device_id": tracker.get(CONF_DEVICE),
                    "sensors": tracker.get(CONF_SENSORS) or [],
                    "target": target.as_dict()
                    if (target := Target.from_tracker(tracker))
                    else None,
                    "keep_last": bool(tracker.get(CONF_KEEP_LAST)),
                    "entity_id": sensor.entity_id if sensor else None,
                    "proxy_sensors": sensor.proxy_sensors if sensor else [],
                    "own_points": sensor.own_points if sensor else 0,
                    "distance_factor": sensor.distance_factor if sensor else 1.0,
                }
            )
    return result


def _estimated_proxies(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """Proxy stimati per piano, uniti tra i sensori attivi."""
    merged: dict[str, dict[str, Any]] = {}
    for sensor in hass.data.get(DOMAIN, {}).get("entities", {}).values():
        for floor, proxies in sensor.proxy_diagnostics.items():
            target = merged.setdefault(floor, {})
            for proxy, data in proxies.items():
                # a parità tiene la stima basata su più campioni
                if proxy not in target or data["samples"] > target[proxy]["samples"]:
                    target[proxy] = data
    return merged


def _guided(map_store: Any, zone: dict[str, Any]) -> list[tuple[str, int, tuple[float, float]]]:
    """Guided calibration points of a room (vertex ids p0, p1, ...)."""
    polygon = [(float(p[0]), float(p[1])) for p in zone["polygon"]]
    if scale := map_store.floor_scale(zone.get("floor")):
        inset = GUIDED_CORNER_INSET_M * scale
    else:
        # piano senza scala: il 10% della dimensione della stanza
        xs, ys = [p[0] for p in polygon], [p[1] for p in polygon]
        inset = 0.1 * min(max(xs) - min(xs), max(ys) - min(ys))
    return guided_points(polygon, inset)


def _misplaced_points(map_store: Any, floor_id: str) -> dict[tuple[str, str], tuple[float, float]]:
    """Recorded points far outside their room, with the position they should have.

    This happens when rooms were redrawn after recording (for example on a
    floor plan uploaded later): guided points (p0, p1, ...) go back to their
    spot in the room, free points to its centre.
    """
    width, height = map_store.floor_size(floor_id)
    tolerance = 0.05 * math.hypot(width, height)
    result: dict[tuple[str, str], tuple[float, float]] = {}
    for room, vertices in map_store.rooms.items():
        zone = map_store.zones.get(room)
        if not zone or zone.get("floor") != floor_id or len(zone.get("polygon") or []) < 3:
            continue
        polygon = [(float(p[0]), float(p[1])) for p in zone["polygon"]]
        guided = _guided(map_store, zone)
        for vertex_id, vertex in vertices.items():
            coords = vertex.get("coords") or {}
            if vertex.get("floor") != floor_id or coords.get("x") is None or coords.get("y") is None:
                continue
            point = (float(coords["x"]), float(coords["y"]))
            if point_in_polygon(point, polygon):
                continue
            if nearest_point_on_polygon(point, polygon)[1] <= tolerance:
                continue
            match = re.fullmatch(r"p(\d+)", vertex_id)
            if match and int(match.group(1)) < len(guided):
                target = guided[int(match.group(1))][2]
            else:
                target = polygon_centroid(polygon)
            result[(room, vertex_id)] = (round(target[0], 1), round(target[1], 1))
    return result


def _known_proxies(hass: HomeAssistant, map_store: Any) -> list[str]:
    """Every proxy with a distance sensor, placed or not."""
    # pylint: disable-next=import-outside-toplevel
    from .sensor import is_distance_sensor

    names = {
        proxy_key(entity.entity_id)
        for entity in er.async_get(hass).entities.values()
        if not entity.disabled_by and is_distance_sensor(entity)
    }
    for tracker in _trackers_info(hass):
        names.update(proxy_key(sensor) for sensor in tracker["proxy_sensors"])
    names.update(map_store.proxies)
    for proxies in _estimated_proxies(hass).values():
        names.update(proxies)
    return sorted(names)


@websocket_api.websocket_command({vol.Required("type"): "ble_fingerprint/config"})
@callback
def ws_get_config(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Mappa completa, proxy stimati e dispositivi tracciati."""
    map_store = get_map_store(hass)
    data = map_store.snapshot()
    # per il pannello bastano coordinate e numero di proxy dei vertici
    data["rooms"] = {
        room: {
            vertex_id: {
                "coords": vertex.get("coords") or {},
                "floor": vertex.get("floor"),
                "proxies": len(vertex.get("distances") or {}),
                "devices": sorted(recorded_by(vertex)),
            }
            for vertex_id, vertex in vertices.items()
        }
        for room, vertices in map_store.rooms.items()
    }
    data["estimated_proxies"] = _estimated_proxies(hass)
    data["known_proxies"] = _known_proxies(hass, map_store)
    # points recorded by older versions, without the device
    data["untagged_points"] = sum(
        1
        for vertices in map_store.rooms.values()
        for vertex in vertices.values()
        if vertex.get("distances") and not recorded_by(vertex)
    )
    data["misplaced_points"] = {
        floor_id: len(found)
        for floor_id in map_store.floors
        if (found := _misplaced_points(map_store, floor_id))
    }
    # floors whose drawings were made on the blank sheet before the plan
    data["fit_from_blank"] = {
        floor_id: factor
        for floor_id in map_store.floors
        if (factor := map_store.fit_from_blank(floor_id)) is not None
    }
    data["trackers"] = _trackers_info(hass)
    data["inset_m"] = GUIDED_CORNER_INSET_M
    connection.send_result(msg["id"], data)


@websocket_api.websocket_command(
    {vol.Required("type"): "ble_fingerprint/floor_image", vol.Required("floor_id"): str}
)
@websocket_api.async_response
async def ws_get_floor_image(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Planimetria del piano come data URL."""
    image = await get_map_store(hass).async_get_floor_image(msg["floor_id"])
    connection.send_result(msg["id"], {"image": image})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "ble_fingerprint/save_floor",
        vol.Optional("floor_id"): vol.Any(None, str),
        vol.Required("name"): _NAME,
        vol.Optional("scale"): vol.Any(None, vol.All(vol.Coerce(float), vol.Range(min=0.01))),
        vol.Optional("image"): str,
        vol.Optional("width"): vol.All(vol.Coerce(int), vol.Range(min=1)),
        vol.Optional("height"): vol.All(vol.Coerce(int), vol.Range(min=1)),
    }
)
@websocket_api.async_response
async def ws_save_floor(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Crea o modifica un piano (nome, planimetria, scala)."""
    map_store = get_map_store(hass)
    floor_id = msg.get("floor_id") or map_store.new_floor_id()
    floor = dict(map_store.floors.get(floor_id, {}))
    floor["name"] = msg["name"]

    if "scale" in msg:
        floor["scale"] = msg["scale"]
    if image := msg.get("image"):
        try:
            floor["image"] = await map_store.async_set_floor_image(floor_id, image)
        except ValueError as err:
            connection.send_error(msg["id"], "invalid_image", str(err))
            return
        old_width, old_height = map_store.floor_size(floor_id)
        floor["width"] = msg.get("width")
        floor["height"] = msg.get("height")
        floor["fitted"] = True
        if floor_id in map_store.floors and floor["width"] and floor["height"]:
            # keep rooms, points and proxies on the same spot of the new plan
            if map_store.floors[floor_id].get("width"):
                sx, sy = floor["width"] / old_width, floor["height"] / old_height
            else:
                # drawn on the blank sheet: same shapes, fitted to the plan
                sx = sy = min(floor["width"] / old_width, floor["height"] / old_height)
            map_store.floors[floor_id] = floor
            map_store.rescale_floor(floor_id, sx, sy)
            floor = map_store.floors[floor_id]

    map_store.floors[floor_id] = floor
    await map_store.async_save()
    connection.send_result(msg["id"], {"floor_id": floor_id, "floor": floor})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "ble_fingerprint/delete_floor", vol.Required("floor_id"): str}
)
@websocket_api.async_response
async def ws_delete_floor(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Elimina un piano con stanze, punti registrati e proxy manuali."""
    map_store = get_map_store(hass)
    if msg["floor_id"] not in map_store.floors:
        connection.send_error(msg["id"], "not_found", "Floor not found")
        return
    await map_store.async_delete_floor(msg["floor_id"])
    await map_store.async_save()
    connection.send_result(msg["id"])


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "ble_fingerprint/save_zone",
        vol.Required("name"): _NAME,
        vol.Optional("old_name"): vol.Any(None, str),
        vol.Required("floor_id"): str,
        vol.Required("polygon"): vol.All([_POINT], vol.Length(min=3, max=64)),
    }
)
@websocket_api.async_response
async def ws_save_zone(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Crea, modifica o rinomina una stanza disegnata."""
    map_store = get_map_store(hass)
    name, old_name = msg["name"], msg.get("old_name")
    if msg["floor_id"] not in map_store.floors:
        connection.send_error(msg["id"], "not_found", "Floor not found")
        return
    try:
        if old_name and old_name != name:
            map_store.rename_room(old_name, name)
        elif not old_name and name in map_store.zones:
            raise ValueError(f"A room called {name} already exists")
    except ValueError as err:
        connection.send_error(msg["id"], "invalid_name", str(err))
        return

    map_store.zones[name] = {"floor": msg["floor_id"], "polygon": msg["polygon"]}
    # i punti già registrati della stanza seguono il piano della stanza
    for vertex in map_store.rooms.get(name, {}).values():
        vertex["floor"] = msg["floor_id"]
    await map_store.async_save()
    connection.send_result(msg["id"])


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "ble_fingerprint/delete_zone", vol.Required("name"): str}
)
@websocket_api.async_response
async def ws_delete_zone(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Elimina una stanza (poligono e punti registrati)."""
    map_store = get_map_store(hass)
    if not map_store.delete_room(msg["name"]):
        connection.send_error(msg["id"], "not_found", "Room not found")
        return
    await map_store.async_save()
    connection.send_result(msg["id"])


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "ble_fingerprint/set_proxy",
        vol.Required("proxy"): str,
        vol.Optional("floor_id"): vol.Any(None, str),
        vol.Optional("x"): vol.Coerce(float),
        vol.Optional("y"): vol.Coerce(float),
        vol.Optional("reset", default=False): bool,
    }
)
@websocket_api.async_response
async def ws_set_proxy(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Corregge (o riporta alla stima) la posizione di un proxy."""
    map_store = get_map_store(hass)
    proxy = proxy_key(msg["proxy"])
    if msg["reset"]:
        map_store.proxies.pop(proxy, None)
    elif "x" in msg and "y" in msg:
        override: dict[str, Any] = {"x": round(msg["x"], 1), "y": round(msg["y"], 1)}
        if msg.get("floor_id"):
            override["floor"] = msg["floor_id"]
        if factor := map_store.proxies.get(proxy, {}).get("factor"):
            override["factor"] = factor
        map_store.proxies[proxy] = override
    else:
        connection.send_error(msg["id"], "invalid_format", "Set x and y, or reset")
        return
    await map_store.async_save()
    connection.send_result(msg["id"])


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "ble_fingerprint/devices"})
@callback
def ws_get_devices(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Dispositivi che hanno sensori di distanza (prima quelli di Bermuda)."""
    # pylint: disable-next=import-outside-toplevel
    from .sensor import is_distance_sensor

    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    devices: dict[str, dict[str, Any]] = {}
    for entity in entity_registry.entities.values():
        if entity.device_id is None or not is_distance_sensor(entity):
            continue
        device = devices.get(entity.device_id)
        if device is None:
            dev = device_registry.async_get(entity.device_id)
            if dev is None:
                continue
            device = devices[entity.device_id] = {
                "device_id": entity.device_id,
                "name": dev.name_by_user or dev.name or entity.device_id,
                "bermuda": entity.platform == BERMUDA_DOMAIN,
                "sensors": [],
                # Bermuda creates its "Distance to ..." sensors disabled: a
                # device with only disabled ones cannot be tracked yet
                "disabled_sensors": 0,
            }
        if entity.disabled_by:
            device["disabled_sensors"] += 1
        else:
            device["sensors"].append(entity.entity_id)

    result = sorted(
        devices.values(), key=lambda d: (not d["bermuda"], d["name"].lower())
    )
    connection.send_result(msg["id"], {"devices": result})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "ble_fingerprint/save_trackers",
        vol.Required("trackers"): [
            vol.Schema(
                {
                    vol.Optional("id"): vol.Any(None, str),
                    vol.Required("name"): _NAME,
                    vol.Optional("device_id"): vol.Any(None, str),
                    vol.Optional("sensors", default=[]): [cv.entity_id],
                    vol.Optional("target"): vol.Any(None, _TARGET),
                    vol.Optional("keep_last", default=False): bool,
                }
            )
        ],
    }
)
@callback
def ws_save_trackers(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Salva l'elenco dei dispositivi tracciati (ricarica l'integrazione)."""
    entries = _entries(hass)
    if not entries:
        connection.send_error(msg["id"], "not_found", "The integration is not set up")
        return

    existing: dict[str, tuple[Any, dict[str, Any]]] = {
        tracker.get(TRACKER_ID): (entry, tracker)
        for entry in entries
        for tracker in entry.options.get(CONF_TRACKERS) or []
    }
    new_by_entry: dict[str, list[dict[str, Any]]] = {e.entry_id: [] for e in entries}

    for item in msg["trackers"]:
        tracker_id = item.get("id")
        entry, old = existing.get(tracker_id, (entries[0], {}))
        tracker = {
            TRACKER_ID: tracker_id if old else secrets.token_hex(6),
            CONF_NAME: item["name"],
            CONF_DEVICE: item.get("device_id"),
            CONF_SENSORS: item.get("sensors") or [],
        }
        if item.get("target"):
            target = Target.parse(item["target"]["kind"], item["target"]["value"])
            if target is None:
                connection.send_error(
                    msg["id"], "invalid_target", f"{item['name']}: not a valid {item['target']['kind']}"
                )
                return
            tracker[CONF_TARGET] = target.as_dict()
        elif old.get("pattern"):
            # trackers of 2.6: kept as they are
            tracker["pattern"] = old["pattern"]
        if item.get("keep_last"):
            tracker[CONF_KEEP_LAST] = True
        if old.get(TRACKER_UNIQUE_ID):
            tracker[TRACKER_UNIQUE_ID] = old[TRACKER_UNIQUE_ID]
        if not (tracker[CONF_DEVICE] or tracker[CONF_SENSORS] or tracker.get(CONF_TARGET) or tracker.get("pattern")):
            connection.send_error(
                msg["id"], "invalid_format", f"{item['name']}: choose a device"
            )
            return
        new_by_entry[entry.entry_id].append(tracker)

    for entry in entries:
        trackers = new_by_entry[entry.entry_id]
        if trackers != (entry.options.get(CONF_TRACKERS) or []):
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, CONF_TRACKERS: trackers}
            )
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {
        vol.Required("type"): "ble_fingerprint/guided_points",
        vol.Required("room"): str,
        # tracker id: "recorded" refers to the points recorded with it
        vol.Optional("tracker"): vol.Any(None, str),
    }
)
@callback
def ws_guided_points(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Punti da registrare per una stanza: centro e angoli, rientrati dai muri."""
    map_store = get_map_store(hass)
    zone = map_store.zones.get(msg["room"])
    if zone is None:
        connection.send_error(msg["id"], "not_found", "Room not found")
        return

    recorded = map_store.rooms.get(msg["room"], {})
    points = []
    for number, (kind, index, (x, y)) in enumerate(_guided(map_store, zone)):
        vertex_id = f"p{number}"
        vertex = recorded.get(vertex_id)
        tracker = msg.get("tracker")
        own = vertex is not None and (tracker is None or tracker in recorded_by(vertex))
        points.append(
            {
                "vertex_id": vertex_id,
                "kind": kind,
                "index": index,
                "x": round(x, 1),
                "y": round(y, 1),
                "recorded": own,
                # recorded with another device only: used with its correction
                "shared": vertex is not None and not own,
            }
        )
    connection.send_result(msg["id"], {"floor_id": zone.get("floor"), "points": points})


@websocket_api.require_admin
@websocket_api.websocket_command({vol.Required("type"): "ble_fingerprint/nearby"})
@callback
def ws_nearby(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Bluetooth devices heard nearby that can be tracked, closest first."""
    tracked = {
        target.value
        for entry in _entries(hass)
        for tracker in entry.options.get(CONF_TRACKERS) or []
        if (target := Target.from_tracker(tracker)) is not None
    }
    connection.send_result(msg["id"], nearby(hass, tracked))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "ble_fingerprint/convert_tracker", vol.Required("tracker"): str}
)
@callback
def ws_convert_tracker(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Follow a device tracked through its distance sensors with BLE Radar's engine.

    The target comes from the device (Bermuda, Private BLE Device): its IRK,
    iBeacon or Bluetooth address. The tracker keeps its id, so its sensor,
    history and calibration stay.
    """
    for entry in _entries(hass):
        trackers = list(entry.options.get(CONF_TRACKERS) or [])
        for index, tracker in enumerate(trackers):
            if tracker.get(TRACKER_ID) != msg["tracker"]:
                continue
            target = device_target(hass, tracker.get(CONF_DEVICE))
            if target is None:
                connection.send_error(msg["id"], "no_target", "No address, iBeacon or IRK found")
                return
            trackers[index] = {
                **{k: v for k, v in tracker.items() if k not in (CONF_DEVICE, CONF_SENSORS)},
                CONF_DEVICE: None,
                CONF_SENSORS: [],
                CONF_TARGET: target.as_dict(),
            }
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, CONF_TRACKERS: trackers}
            )
            connection.send_result(msg["id"], {"target": target.as_dict()})
            return
    connection.send_error(msg["id"], "not_found", "Tracked device not found")


def device_target(hass: HomeAssistant, device_id: str | None) -> Target | None:
    """Address, iBeacon or IRK of a device of another integration."""
    device = dr.async_get(hass).async_get(device_id) if device_id else None
    if device is None:
        return None
    for entry_id in device.config_entries:
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is not None and entry.domain == "private_ble_device":
            if target := Target.parse(KIND_IRK, str(entry.data.get("irk", ""))):
                return target
    pairs = set(device.connections) | set(device.identifiers)
    for kind, value in pairs:
        if kind == "private_ble_device" and (target := Target.parse(KIND_IRK, value)):
            return target
    for kind, value in pairs:
        if kind == "ibeacon" and (target := Target.parse(KIND_IBEACON, value.replace("-", ""))):
            return target
    for kind, value in pairs:
        if kind == dr.CONNECTION_BLUETOOTH and (target := Target.parse(KIND_ADDRESS, value)):
            return target
    return None


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "ble_fingerprint/fit_floor", vol.Required("floor_id"): str}
)
@websocket_api.async_response
async def ws_fit_floor(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Enlarge drawings made on the blank sheet to the floor plan."""
    map_store = get_map_store(hass)
    factor = map_store.fit_from_blank(msg["floor_id"])
    if factor is None:
        connection.send_error(msg["id"], "not_found", "Nothing to fit on this floor")
        return
    map_store.rescale_floor(msg["floor_id"], factor, factor)
    map_store.floors[msg["floor_id"]]["fitted"] = True
    await map_store.async_save()
    connection.send_result(msg["id"], {"factor": round(factor, 3)})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "ble_fingerprint/fix_points", vol.Required("floor_id"): str}
)
@websocket_api.async_response
async def ws_fix_points(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Move recorded points far outside their room back into it."""
    map_store = get_map_store(hass)
    found = _misplaced_points(map_store, msg["floor_id"])
    for (room, vertex_id), (x, y) in found.items():
        vertex = map_store.rooms[room][vertex_id]
        vertex["coords"] = {**(vertex.get("coords") or {}), "x": x, "y": y}
    if found:
        await map_store.async_save()
    connection.send_result(msg["id"], {"moved": len(found)})


@websocket_api.require_admin
@websocket_api.websocket_command(
    {
        vol.Required("type"): "ble_fingerprint/clear_points",
        # tracker id: only its measurements; omitted: every recorded point
        vol.Optional("tracker"): vol.Any(None, str),
    }
)
@websocket_api.async_response
async def ws_clear_points(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Delete the calibration (recorded points); rooms and proxies stay."""
    map_store = get_map_store(hass)
    removed = map_store.clear_points(msg.get("tracker"))
    await map_store.async_save()
    connection.send_result(msg["id"], {"removed": removed})


@websocket_api.websocket_command({vol.Required("type"): "ble_fingerprint/signal"})
@callback
def ws_signal(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """State of the automatic signal calibration."""
    # pylint: disable-next=import-outside-toplevel
    from .signal_model import signal_status

    connection.send_result(msg["id"], signal_status(get_map_store(hass)))


@websocket_api.require_admin
@websocket_api.websocket_command(
    {vol.Required("type"): "ble_fingerprint/signal_enable", vol.Required("enabled"): bool}
)
@websocket_api.async_response
async def ws_signal_enable(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict
) -> None:
    """Use (or not) the automatic signal calibration."""
    map_store = get_map_store(hass)
    if msg["enabled"]:
        map_store.data.pop("signal_disabled", None)
    else:
        map_store.data["signal_disabled"] = True
    await map_store.async_save()
    connection.send_result(msg["id"])
