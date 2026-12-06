"""Automatic signal calibration from the floor plan.

For every point recorded in the calibration BLE Radar knows where the device
was (the point on the floor plan), where the proxies are (placed by hand) and,
with the scale of the floor, the true distance from each proxy. With the RSSI
measured there, the log-distance model can be fitted to the house:

    rssi = A[proxy] + B[device] - 10 * n * log10(distance)

* ``A[proxy]``: the signal at 1 m of each proxy (it includes the differences
  between proxies and the loss of a proxy inside a wall box);
* ``n``: the attenuation of the house;
* ``B[device]``: how much stronger (or weaker) each device transmits than the
  reference one (the device with most points, B = 0).

It is a linear least-squares problem; outliers (a body between phone and
proxy, a reflection) are dropped and the fit is done again.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import math
import statistics
from typing import Any

from .geometry import _solve

ATTENUATION_LIMITS = (1.5, 5.0)
# vertical offset (m) between phone and proxy, added to the floor distance
HEIGHT_M = 0.5
MIN_POINTS = 4
MIN_PER_PROXY = 3
MIN_OBSERVATIONS = 12


@dataclass
class Observation:
    device: str
    proxy: str
    rssi: float
    distance: float  # true distance, metres


@dataclass
class SignalModel:
    """The fitted model (or a model given by hand)."""

    attenuation: float
    proxies: dict[str, float]  # A, dBm at 1 m
    devices: dict[str, float] = field(default_factory=dict)  # B, dB
    observations: int = 0
    points: int = 0
    error_m: float | None = None  # median error of the distances

    def distance(self, proxy: str, device: str | None, rssi: float) -> float | None:
        """Distance (m) from a proxy for an RSSI, None if the proxy is not calibrated."""
        if (ref := self.proxies.get(proxy)) is None:
            return None
        offset = self.devices.get(device, 0.0) if device else 0.0
        return 10 ** ((ref + offset - rssi) / (10 * self.attenuation))

    def as_dict(self) -> dict[str, Any]:
        return {
            "attenuation": round(self.attenuation, 3),
            "proxies": {k: round(v, 2) for k, v in sorted(self.proxies.items())},
            "devices": {k: round(v, 2) for k, v in sorted(self.devices.items())},
            "observations": self.observations,
            "points": self.points,
            "error_m": None if self.error_m is None else round(self.error_m, 2),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> SignalModel | None:
        if not isinstance(data, dict):
            return None
        try:
            return cls(
                attenuation=float(data["attenuation"]),
                proxies={str(k): float(v) for k, v in (data.get("proxies") or {}).items()},
                devices={str(k): float(v) for k, v in (data.get("devices") or {}).items()},
                observations=int(data.get("observations", 0)),
                points=int(data.get("points", 0)),
                error_m=None if data.get("error_m") is None else float(data["error_m"]),
            )
        except (KeyError, TypeError, ValueError):
            return None


def observations(map_store: Any) -> tuple[list[Observation], dict[str, Any]]:
    """Observations usable for the fit, and what is missing (for the page)."""
    proxies = {
        name: data for name, data in map_store.proxies.items()
        if isinstance(data.get("x"), (int, float)) and isinstance(data.get("y"), (int, float))
    }
    found: list[Observation] = []
    points = 0
    without_scale: set[str] = set()
    without_rssi = 0
    for vertices in map_store.rooms.values():
        for vertex in vertices.values():
            floor = vertex.get("floor")
            coords = vertex.get("coords") or {}
            if coords.get("x") is None or coords.get("y") is None:
                continue
            if not vertex.get("rssi"):
                without_rssi += 1
                continue
            scale = map_store.floor_scale(floor)
            if not scale:
                without_scale.add(str(floor))
                continue
            used = False
            for device, readings in vertex["rssi"].items():
                for proxy, rssi in readings.items():
                    position = proxies.get(proxy)
                    if position is None or position.get("floor") != floor:
                        continue
                    floor_m = math.hypot(
                        float(coords["x"]) - position["x"], float(coords["y"]) - position["y"]
                    ) / scale
                    found.append(
                        Observation(device, proxy, float(rssi), math.hypot(floor_m, HEIGHT_M))
                    )
                    used = True
            points += used
    return found, {
        "points": points,
        "points_without_rssi": without_rssi,
        "floors_without_scale": sorted(without_scale),
        "placed_proxies": len(proxies),
    }


def fit(found: list[Observation]) -> SignalModel | None:
    """Least-squares fit of the model, None when the data are not enough."""
    data = list(found)
    model = None
    for _ in range(3):
        model = _fit_once(data)
        if model is None:
            return None
        # proxies heard at too few points are left out of the model
        data = [o for o in data if o.proxy in model.proxies]
        residuals = [_residual(model, o) for o in data]
        spread = statistics.median(abs(r) for r in residuals) * 1.4826 or 1.0
        kept = [o for o, r in zip(data, residuals, strict=True) if abs(r) <= 2.5 * spread + 1.0]
        if len(kept) == len(data):
            break
        data = kept
    if model is None:
        return None
    errors = []
    for o in data:
        estimate = model.distance(o.proxy, o.device, o.rssi)
        if estimate is not None:
            errors.append(abs(estimate - o.distance))
    model.error_m = statistics.median(errors) if errors else None
    model.observations = len(data)
    return model


def _residual(model: SignalModel, o: Observation) -> float:
    predicted = (
        model.proxies[o.proxy] + model.devices.get(o.device, 0.0)
        - 10 * model.attenuation * math.log10(o.distance)
    )
    return o.rssi - predicted


def _fit_once(data: list[Observation], attenuation: float | None = None) -> SignalModel | None:
    per_proxy: dict[str, int] = {}
    for o in data:
        per_proxy[o.proxy] = per_proxy.get(o.proxy, 0) + 1
    data = [o for o in data if per_proxy[o.proxy] >= MIN_PER_PROXY]
    if len(data) < MIN_OBSERVATIONS:
        return None
    proxies = sorted({o.proxy for o in data})
    per_device: dict[str, int] = {}
    for o in data:
        per_device[o.device] = per_device.get(o.device, 0) + 1
    reference = max(per_device, key=lambda d: (per_device[d], d))
    devices = sorted(d for d in per_device if d != reference)
    columns = len(proxies) + len(devices) + (0 if attenuation is not None else 1)

    # normal equations of the linear least squares
    ata = [[0.0] * columns for _ in range(columns)]
    atb = [0.0] * columns
    for o in data:
        row = [0.0] * columns
        row[proxies.index(o.proxy)] = 1.0
        if o.device != reference:
            row[len(proxies) + devices.index(o.device)] = 1.0
        target = o.rssi
        slope = -10 * math.log10(o.distance)
        if attenuation is None:
            row[-1] = slope
        else:
            target -= slope * attenuation
        for i in range(columns):
            if row[i]:
                atb[i] += row[i] * target
                for j in range(columns):
                    if row[j]:
                        ata[i][j] += row[i] * row[j]
    solution = _solve(ata, atb)
    if solution is None:
        return None
    n = attenuation if attenuation is not None else solution[-1]
    low, high = ATTENUATION_LIMITS
    if attenuation is None and not low <= n <= high:
        # distances too similar to tell the attenuation: keep it in range
        return _fit_once(data, min(max(n, low), high))
    return SignalModel(
        attenuation=n,
        proxies={p: solution[i] for i, p in enumerate(proxies)},
        devices={reference: 0.0, **{d: solution[len(proxies) + i] for i, d in enumerate(devices)}},
        points=0,
    )


def update_signal(hass: Any, map_store: Any) -> SignalModel | None:
    """Fit the model on the recorded points and give it to the engine.

    Called before saving the map: the model is stored with it ("signal").
    """
    # pylint: disable-next=import-outside-toplevel
    from .tracking import get_hub

    found, info = observations(map_store)
    model = fit(found)
    if model is not None:
        model.points = info["points"]
        map_store.data["signal"] = model.as_dict()
    else:
        map_store.data.pop("signal", None)
    get_hub(hass).signal = None if map_store.data.get("signal_disabled") else model
    return model


def signal_status(map_store: Any) -> dict[str, Any]:
    """What the sidebar page shows about the automatic calibration."""
    found, info = observations(map_store)
    proxies: dict[str, int] = {}
    for o in found:
        proxies[o.proxy] = proxies.get(o.proxy, 0) + 1
    return {
        **info,
        "observations": len(found),
        "observations_by_proxy": dict(sorted(proxies.items())),
        "needed": {"points": MIN_POINTS, "observations": MIN_OBSERVATIONS, "per_proxy": MIN_PER_PROXY},
        "model": map_store.data.get("signal"),
        "enabled": not map_store.data.get("signal_disabled"),
    }


def load_signal(hass: Any, map_store: Any) -> None:
    """Model saved with the map, at startup."""
    # pylint: disable-next=import-outside-toplevel
    from .tracking import get_hub

    model = SignalModel.from_dict(map_store.data.get("signal"))
    get_hub(hass).signal = None if map_store.data.get("signal_disabled") else model
