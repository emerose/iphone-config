"""`info`: device name, model, iOS version, storage, battery."""

from __future__ import annotations

from typing import Any

from iphonectl.errors import IphoneError


def _gb(n: Any) -> float | None:
    return round(n / 1e9, 1) if isinstance(n, int | float) else None


def _num(b: dict[str, Any], key: str) -> Any:
    """A battery value from the top level, else from ``BatteryData`` (iOS 27 keeps the
    capacities there)."""
    v = b.get(key)
    if v is None:
        v = (b.get("BatteryData") or {}).get(key)
    return v if isinstance(v, int | float) and not isinstance(v, bool) else None


def summarize_battery(b: dict[str, Any]) -> dict[str, Any]:
    """Battery state and an estimate of its health.

    ``health_percent_estimate`` is NominalChargeCapacity (else AppleRawMaxCapacity, else
    FullChargeCapacity) over DesignCapacity. It is the battery's own counter, not the
    Maximum Capacity figure in Settings > Battery > Battery Health, which can differ by a
    few points. A missing report gives an empty summary.
    """
    b = b or {}
    out: dict[str, Any] = {}
    if "CurrentCapacity" in b:
        out["percent"] = b["CurrentCapacity"]
    if "IsCharging" in b:
        out["charging"] = bool(b["IsCharging"])
    if "ExternalConnected" in b:
        out["external_power"] = bool(b["ExternalConnected"])
    if "FullyCharged" in b:
        out["fully_charged"] = bool(b["FullyCharged"])
    cycles = _num(b, "CycleCount")
    if cycles is not None:
        out["cycle_count"] = cycles
    temp = _num(b, "Temperature")
    if temp is not None:
        out["temperature_c"] = round(temp / 100, 1)
    design = _num(b, "DesignCapacity")
    full = (
        _num(b, "NominalChargeCapacity")
        or _num(b, "AppleRawMaxCapacity")
        or _num(b, "FullChargeCapacity")
    )
    if design:
        out["design_mah"] = design
    if full:
        out["full_charge_mah"] = full
    if design and full:
        out["health_percent_estimate"] = round(100 * full / design)
    return out


def cmd_battery(args, ctx) -> dict[str, Any]:
    data = summarize_battery(ctx.session().battery())
    if "health_percent_estimate" in data:
        data["note"] = (
            "Health is estimated from the battery's own counters (full charge over design "
            "capacity). Settings > Battery > Battery Health may show a Maximum Capacity a few "
            "points different; Apple's service threshold is 80%."
        )
    return data


def cmd_info(args, ctx) -> dict[str, Any]:
    s = ctx.session()
    v = s.lockdown_values()
    data: dict[str, Any] = {
        "udid": s.ref.udid,
        "name": v.get("DeviceName"),
        "product_type": v.get("ProductType"),
        "hardware_model": v.get("HardwareModel"),
        "device_class": v.get("DeviceClass"),
        "ios": v.get("ProductVersion"),
        "build": v.get("BuildVersion"),
        "passcode_set": v.get("PasswordProtected"),
    }
    try:
        d = s.disk_usage()
        data["storage"] = {
            "total_gb": _gb(d.get("TotalDiskCapacity")),
            "data_total_gb": _gb(d.get("TotalDataCapacity")),
            "data_available_gb": _gb(d.get("TotalDataAvailable", d.get("AmountDataAvailable"))),
        }
    except IphoneError as e:
        data["storage"] = {"error": e.message}
    try:
        data["battery"] = summarize_battery(s.battery())
    except IphoneError as e:
        data["battery"] = {"error": e.message}
    return data
