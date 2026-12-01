"""Thermal Stress Engine — heat stress and frost risk in real time.

Uses leaf temperature from IR sensor and air temperature from weather API.
Thresholds per species are queried from BioOrchestrator.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class ThermalThresholds:
    heat_damage_c: float = 35.0      # leaf temp above which damage begins
    frost_damage_c: float = -2.0     # air temp below which damage begins
    heat_accum_hours: int = 6        # hours above threshold to flag stress


@dataclass
class ThermalResult:
    condition: str = "no_stress"  # no_stress | heat_warning | heat_stress | frost_warning | frost_damage
    severity: str = "LOW"         # LOW | MEDIUM | HIGH | CRITICAL
    data_fidelity: str = "regional_proxy"


def evaluate_thermal_stress(
    leaf_temp: float | None,
    air_temp: float | None,
    air_temp_min_24h: float | None = None,
    thresholds: ThermalThresholds | None = None,
    fidelity: str = "regional_proxy",
) -> ThermalResult | None:
    """Evaluate heat and frost stress from temperature data.

    Args:
        leaf_temp: Current canopy temperature from IR sensor (°C)
        air_temp: Current air temperature (°C)
        air_temp_min_24h: Minimum air temp in last 24h (°C)
        thresholds: Species-specific damage thresholds
        fidelity: dataFidelity level from input sources

    Returns:
        ThermalResult with condition and severity, or None when there is neither a canopy
        temperature nor a minimum to evaluate (not the same as no stress)
    """
    if leaf_temp is None and air_temp_min_24h is None:
        return None
    th = thresholds or ThermalThresholds()
    result = ThermalResult(data_fidelity=fidelity)

    if leaf_temp is not None:
        if leaf_temp > th.heat_damage_c:
            excess = leaf_temp - th.heat_damage_c
            if excess > 5:
                result.condition = "heat_stress"
                result.severity = "CRITICAL"
            elif excess > 2:
                result.condition = "heat_stress"
                result.severity = "HIGH"
            else:
                result.condition = "heat_warning"
                result.severity = "MEDIUM"

    if air_temp_min_24h is not None and air_temp_min_24h < th.frost_damage_c:
        deficit = th.frost_damage_c - air_temp_min_24h
        if deficit > 5:
            frost_condition = "frost_damage"
            frost_severity = "CRITICAL"
        elif deficit > 2:
            frost_condition = "frost_damage"
            frost_severity = "HIGH"
        else:
            frost_condition = "frost_warning"
            frost_severity = "MEDIUM"

        # Frost takes priority over heat in severity
        if frost_severity == "CRITICAL" or result.severity != "CRITICAL":
            result.condition = frost_condition
            result.severity = frost_severity

    return result


# A minimum this far under the stage limit is critical (design ASSUMPTION, owner-approved 25-11).
FROST_CRITICAL_MARGIN_C = 2.0


def _stage_limit(stage: str | None, limits: list | None) -> float | None:
    """Sourced frost limit of `stage` from crop-context's `frost_by_stage` rows, or None."""
    if not stage:
        return None
    for row in limits or []:
        if not isinstance(row, dict) or row.get("stage") != stage:
            continue
        value = row.get("threshold_c")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


def frost_verdict(
    tmin_c: float | None,
    stage: str | None,
    limits: list | None,
    fidelity: str = "regional_proxy",
) -> ThermalResult | None:
    """Verdict on yesterday's minimum air temperature for the crop's current stage.

    No minimum → None. Minimum above 0 °C → no_stress. A frost (<= 0 °C) is judged only
    against a sourced limit for that stage: at or under it → frost_damage (HIGH, CRITICAL
    at FROST_CRITICAL_MARGIN_C or more under it); above it → frost_warning. No limit for
    the stage → None: there is no default limit.
    """
    if tmin_c is None:
        return None
    if tmin_c > 0.0:
        return ThermalResult(condition="no_stress", severity="LOW", data_fidelity=fidelity)
    limit = _stage_limit(stage, limits)
    if limit is None:
        return None
    if tmin_c <= limit:
        severity = "CRITICAL" if limit - tmin_c >= FROST_CRITICAL_MARGIN_C else "HIGH"
        return ThermalResult(condition="frost_damage", severity=severity, data_fidelity=fidelity)
    return ThermalResult(condition="frost_warning", severity="MEDIUM", data_fidelity=fidelity)
