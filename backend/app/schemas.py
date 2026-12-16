"""
Crop Health Module — Pydantic Schemas

Data contracts for inputs, outputs, and intermediate representations.
All NGSI-LD entities follow the Smart Data Models conventions.
"""

from __future__ import annotations

import enum
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import (
    BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr,
    ValidationError, field_validator, model_validator,
)

from app.engines.root_zone import SoilHorizon
from app.engines.water_stress_level import WaterStressIndicator

logger = logging.getLogger(__name__)


# ── Enums ─────────────────────────────────────────────────────────────────────


class Severity(str, enum.Enum):
    """MDS / water stress severity levels."""
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class RecommendedAction(str, enum.Enum):
    """Standardised action recommendations."""
    NO_ACTION = "NO_ACTION"
    MONITOR = "MONITOR"
    IRRIGATE_SCHEDULED = "IRRIGATE_SCHEDULED"
    IRRIGATE_IMMEDIATE = "IRRIGATE_IMMEDIATE"


class MetricType(str, enum.Enum):
    """Sensor metric types this module processes."""
    LEAF_TEMPERATURE = "leafTemperature"
    TRUNK_DIAMETER = "trunkDiameter"
    SOIL_MOISTURE = "soilMoisture"
    SOIL_PH = "soilPh"
    SOIL_EC = "soilEC"
    SOIL_TEMPERATURE = "soilTemp"
    AIR_TEMPERATURE = "airTemperature"
    RELATIVE_HUMIDITY = "relativeHumidity"
    PAR = "photosyntheticPhotonFluxDensity"
    SOLAR_RADIATION = "solarRadiation"


# ── Sensor Reading ────────────────────────────────────────────────────────────


class SensorReading(BaseModel):
    """Normalised sensor reading extracted from FIWARE notification."""
    entity_id: str
    metric_type: MetricType
    value: float
    timestamp: datetime
    parcel_id: str | None = None  # resolved from entity relationship


# ── Redis Sliding Window ──────────────────────────────────────────────────────


class TimeseriesPoint(BaseModel):
    """A single timestamped value stored in the Redis sliding window."""
    ts: float  # UNIX timestamp
    value: float


# ── Weather Data ──────────────────────────────────────────────────────────────


class InstantValue(BaseModel):
    """A candidate instantaneous value of one meteo variable, to pair with a leaf reading.

    ``source`` is ``iot_sensor`` (the parcel's own open-field sensor) or
    ``regional_proxy`` (an hourly WeatherObserved linked to the parcel);
    ``observed_ts`` is its observation epoch time when the source gives one.
    """
    model_config = ConfigDict(frozen=True)

    value: float
    source: Literal["iot_sensor", "regional_proxy"]
    observed_ts: float | None = None


class WeatherSnapshot(BaseModel):
    """Subset of weather_observations relevant for crop health."""
    temp_air: float = Field(..., description="Air temperature °C")
    humidity_pct: float | None = Field(None, description="Relative humidity %; None when unavailable")
    precip_mm: float = Field(0.0, description="Precipitation mm")
    eto_mm: float = Field(0.0, description="Reference evapotranspiration mm")
    radiation_wm2: float | None = Field(None, description="Solar radiation W/m²")
    # Per meteo variable (air_temp_c, rh_pct, solar_radiation_wm2, ...): where the value
    # came from (resolve_meteo_context vocab) and, when known, its observation epoch time.
    fidelity: dict[str, str] = Field(default_factory=dict)
    observed_at_ts: dict[str, float] = Field(default_factory=dict)
    # Per variable, the sources that may pair with a leaf reading (CWSI), best first.
    # Kept apart from the precedence-resolved values above, which other engines use.
    instantaneous: dict[str, list[InstantValue]] = Field(default_factory=dict)


# ── Phenology Parameters (from BioOrchestrator or defaults) ──────────────────


class PhenologyProvenance(BaseModel):
    """Scientific provenance of a phenology parameter."""
    doi: str | None = None
    short: str | None = None
    author: str | None = None
    year: int | None = None
    institution: str | None = None
    method: str | None = None
    conditions: str | None = None


class PhenologyAlternative(BaseModel):
    """Alternative parameter value from a different source."""
    kc: float | None = None
    source_short: str | None = None
    source_doi: str | None = None
    conditions: str | None = None


class _RefModel(BaseModel):
    """Base for bioorch water-stress reference objects (camelCase on the wire)."""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


_Num = StrictFloat | StrictInt


class UpperLimit(_RefModel):
    """Upper limit (fully stressed canopy) of the CWSI baseline."""
    form: Literal["constant", "linear_vpd", "idso1981"]
    value_c: _Num | None = Field(None, alias="valueC")
    a0_c: _Num | None = Field(None, alias="a0C")
    a1_c_per_kpa: _Num | None = Field(None, alias="a1CPerKpa")

    @model_validator(mode="after")
    def _form_needs_its_numbers(self) -> "UpperLimit":
        if self.form == "constant" and self.value_c is None:
            raise ValueError("constant upper limit needs valueC")
        if self.form == "linear_vpd" and (self.a0_c is None or self.a1_c_per_kpa is None):
            raise ValueError("linear_vpd upper limit needs a0C and a1CPerKpa")
        return self


class ValidWindow(_RefModel):
    """Conditions under which the baseline was measured and may be applied."""
    solar_hour_from: _Num | None = Field(None, alias="solarHourFrom")
    solar_hour_to: _Num | None = Field(None, alias="solarHourTo")
    vpd_kpa_min: _Num | None = Field(None, alias="vpdKpaMin")
    vpd_kpa_max: _Num | None = Field(None, alias="vpdKpaMax")
    hours_after_sunrise: _Num | None = Field(None, alias="hoursAfterSunrise", ge=0)
    hours_before_sunset: _Num | None = Field(None, alias="hoursBeforeSunset", ge=0)
    clear_sky: StrictBool = Field(..., alias="clearSky")

    @model_validator(mode="after")
    def _daylight_hours_are_a_pair_and_exclusive(self) -> "ValidWindow":
        after, before = self.hours_after_sunrise, self.hours_before_sunset
        if (after is None) != (before is None):
            raise ValueError("hoursAfterSunrise and hoursBeforeSunset must be given together")
        if after is not None and (
            self.solar_hour_from is not None or self.solar_hour_to is not None
        ):
            raise ValueError("hoursAfterSunrise/hoursBeforeSunset cannot combine with solarHourFrom/To")
        return self


class CwsiBaseline(_RefModel):
    """Non-water-stressed baseline: (Tc - Ta) = a0 + a1 * VPD."""
    id: StrictStr
    cultivar: StrictStr | None = None
    stages: list[StrictStr] | None = None  # None = all stages
    condition: StrictStr | None = None
    a0_c: _Num = Field(..., alias="a0C")
    a1_c_per_kpa: _Num = Field(..., alias="a1CPerKpa")
    upper: UpperLimit
    valid: ValidWindow
    site: StrictStr | None = None
    evidence: StrictStr | None = None
    source_id: StrictStr | None = Field(None, alias="sourceId")
    ref: StrictStr | None = None
    assumption: StrictStr | None = None


class StageWaterFlags(_RefModel):
    """Water sensitivity of one GDD stage. water_sensitive is true | false | "unknown"."""
    water_sensitive: StrictBool | Literal["unknown"] = Field(..., alias="waterSensitive")
    rdi_tolerant: StrictBool | None = Field(None, alias="rdiTolerant")
    source_ids: list[StrictStr] = Field(default_factory=list, alias="sourceIds")
    ref: StrictStr | None = None


class SenescenceRule(_RefModel):
    """How the end of the season is read from the NDVI series (post-maturity)."""
    method: Literal["timesat_amplitude"]
    end_fraction: _Num = Field(..., alias="endFraction", gt=0, lt=1)
    gate_stage: StrictStr = Field(..., alias="gateStage")
    source_id: StrictStr = Field(..., alias="sourceId")
    ref: StrictStr | None = None


class Citation(_RefModel):
    """Citation text of one source id used by the reference."""
    source_id: StrictStr = Field(..., alias="sourceId")
    text: StrictStr
    url: StrictStr | None = None


class WaterStressReference(_RefModel):
    """Water-stress reference of a species as served by bioorch.

    ``stages`` may carry the key ``post_maturity`` (flags used once the senescence
    rule confirms the end of the season). ``senescence`` and ``citations`` are
    optional extras: a malformed one degrades to None / [] with one warning and
    never drops the rest of the reference.
    """
    baselines: list[CwsiBaseline] = Field(default_factory=list)
    stages: dict[str, StageWaterFlags] = Field(default_factory=dict)
    source_ids: list[StrictStr] = Field(default_factory=list, alias="sourceIds")
    senescence: SenescenceRule | None = None
    citations: list[Citation] = Field(default_factory=list)

    @field_validator("senescence", mode="wrap")
    @classmethod
    def _lenient_senescence(cls, value: Any, handler: Any) -> SenescenceRule | None:
        try:
            return handler(value)
        except ValidationError as exc:
            logger.warning("water_stress_reference.senescence ignored (malformed): %s",
                           str(exc).splitlines()[0] if str(exc) else "invalid")
            return None

    @field_validator("citations", mode="wrap")
    @classmethod
    def _lenient_citations(cls, value: Any, handler: Any) -> list[Citation]:
        try:
            return handler(value)
        except ValidationError as exc:
            logger.warning("water_stress_reference.citations ignored (malformed): %s",
                           str(exc).splitlines()[0] if str(exc) else "invalid")
            return []


class PhenologyParams(BaseModel):
    """Species- and stage-specific agronomic coefficients with provenance.

    Kc: crop coefficient for water balance.
    mds_ref: reference MDS for the species at current stage; None when the
        crop has no dendrometer reference (e.g. cereals).

    Confidence intervals and provenance are present when data comes
    from the BioOrchestrator knowledge graph (non-default).
    """
    kc: float = Field(0.85, description="Crop coefficient")
    mds_ref: float | None = Field(150.0, description="Reference MDS (µm); None = no reference")
    species: str = "generic"
    stage: str = "vegetative"
    is_default: bool = True  # True if using hardcoded fallbacks

    # Extended fields from BioOrchestrator (v0.2+)
    scientific_name: str | None = None
    stage_description: str | None = None
    kc_confidence_interval: list[float] | None = None
    mds_ref_confidence_interval: list[float] | None = None
    cultivar: str | None = None
    management: str | None = None
    climate_zone: str | None = None
    match_level: str | None = None
    provenance: PhenologyProvenance | None = None
    alternatives: list[PhenologyAlternative] = Field(default_factory=list)
    stage_gdd_min: float | None = None
    stage_gdd_max: float | None = None
    stage_base_temp: float | None = None
    # None when bioorch serves none or a malformed one (Ks fallback, never raises)
    water_stress_reference: WaterStressReference | None = None


# ── Engine Results ────────────────────────────────────────────────────────────


class CWSIResult(BaseModel):
    """Crop Water Stress Index calculation result."""
    cwsi: float = Field(..., ge=0.0, le=1.0)
    vpd_kpa: float
    temp_canopy: float
    temp_air: float
    d1: float
    d2: float
    data_fidelity: str = "regional_proxy"  # iot_canopy | satellite_lst | regional_proxy
    temp_source: str = "none"  # leaf_temperature | satellite_lst | weather_proxy
    lst_sensing_date: str | None = None  # YYYY-MM-DD of Landsat scene
    # Published baseline used (None for the legacy d1/d2 path)
    method_ref: str | None = None
    baseline_id: str | None = None
    nwsb_c: float | None = None
    upper_c: float | None = None


class MDSResult(BaseModel):
    """Maximum Daily Shrinkage result."""
    mds_um: float = Field(..., description="MDS in micrometers")
    mds_ref: float
    ratio: float  # mds_um / mds_ref
    severity: Severity
    window_max: float
    window_min: float


class WaterBalanceResult(BaseModel):
    """Dynamic water balance result."""
    balance_mm: float
    precip_mm: float
    etc_mm: float  # ETo × Kc
    kc: float | None = None  # None: the stored day's Kc could not be confirmed
    deficit: bool


# ── Soil Properties ────────────────────────────────────────────────────────


class SoilProperties(BaseModel):
    """Soil physical properties from the soil module."""
    sand_pct: float = 40.0
    clay_pct: float = 20.0
    silt_pct: float = 40.0
    organic_carbon_pct: float = 1.0
    field_capacity: float = 0.27       # cm³/cm³
    wilting_point: float = 0.12        # cm³/cm³
    ksat_mm_h: float = 13.0            # mm/h
    scs_hydrologic_group: str = "B"
    usda_texture_class: str = "loam"
    ph: float | None = None
    source: str = "default_modeled"
    has_data: bool = False
    # True only when BOTH field capacity and wilting point were read from the Soil
    # module as finite numbers (fc > wp); False when any value is a default.
    hydraulics_from_soil: bool = False
    # The soil module's horizons with usable field capacity and wilting point; empty when
    # the soil came from a single value. ``soil_for_root`` reads FC and WP from them.
    horizons: tuple[SoilHorizon, ...] = ()
    # False when the roots reach a depth the horizons do not describe.
    root_zone_complete: bool = True


@dataclass(frozen=True)
class WaterStress:
    """Shade-aware water stress index (0 = no stress, 1 = full stress)."""
    index: float | None
    fidelity: str
    observed_at: datetime | None
    shade_fraction: float | None
    # Timestamp of the latest PAR sample behind shade_fraction (None when unknown).
    shade_observed_at: datetime | None = None


class SoilWaterBalanceResult(BaseModel):
    """Soil-aware water balance with AWC tracking (FAO-56 Ks)."""
    sw_mm: float = 0.0
    awc_mm: float = 0.0
    sw_ratio: float = 0.0
    deficit_mm: float = 0.0
    excess_mm: float = 0.0
    inflow_mm: float = 0.0
    etc_mm: float = 0.0
    root_depth_mm: float = 300.0
    stress_level: str = "none"
    soil_moisture_confidence: str = "low"
    # FAO-56 extensions
    raw_mm: float = 0.0
    depletion_fraction_p: float = 0.50
    stress_coefficient_ks: float = 1.0
    actual_et_mm: float = 0.0
    deep_percolation_mm: float = 0.0
    # False when the day's flows (inflow, ETc, ETa, percolation) are unknown.
    day_flows_known: bool = True


class WaterloggingRiskResult(BaseModel):
    """Waterlogging/anoxia risk from excess water vs drainage."""
    excess_mm: float = 0.0
    drainage_rate_mm_h: float = 0.0
    saturation_hours: float = 0.0
    risk_level: str = "LOW"
    condition: str = "normal"
    scs_group: str = "B"
    ksat_mm_h: float = 13.0


# ── Thermal Stress Result ─────────────────────────────────────────────────


class ThermalStressResult(BaseModel):
    """Heat stress and frost risk evaluation result."""
    condition: str = "no_stress"  # no_stress | heat_warning | heat_stress | frost_warning | frost_damage
    severity: str = "LOW"
    data_fidelity: str = "regional_proxy"


# ── Vigor Result ──────────────────────────────────────────────────────────


class VigorResult(BaseModel):
    """Crop vigor composite index."""
    vigor_index: float = Field(0.0, ge=0.0, le=1.0)
    growth_anomaly: float = 0.0
    index_used: str = "NDVI"
    condition: str = "normal"
    data_fidelity: str = "modeled_opendata"


# ── VHI / ASIS Result ──────────────────────────────────────────────────────


class VHIResult(BaseModel):
    """Vegetation Health Index and components (FAO Cap 6)."""
    vci: float | None = Field(None, ge=0.0, le=100.0)
    tci: float | None = Field(None, ge=0.0, le=100.0)
    vhi: float | None = Field(None, ge=0.0, le=100.0)
    asi_pct: float | None = Field(None, ge=0.0, le=100.0)
    tci_source: str = "none"
    data_fidelity: str = "none"


class VHIClimatologyWindow(BaseModel):
    """Transparent tracking of what NDVI+LST climatology was used for VHI."""
    period_start: str | None = None
    period_end: str | None = None
    sample_count: int = 0
    filter_criteria: str = "none"
    is_reliable: bool = False
    reason: str | None = None
    lst_climatology_reliable: bool = False
    lst_sample_count: int = 0


# ── SAR Moisture & Flood ───────────────────────────────────────────────────


class SARResult(BaseModel):
    """SAR-derived moisture and flood (Sentinel-1)."""
    is_flooded: bool = False
    flood_stage: str = "none"
    surface_moisture_index: float = Field(0.5, ge=0.0, le=1.0)
    waterlogging_risk: str = "low"
    data_fidelity: str = "modeled_opendata"


# ── Composite Stress Result ────────────────────────────────────────────────


class CompositeStressResult(BaseModel):
    """Weighted stress index combining water + thermal + vigor (Ky FAO-33)."""
    composite_index: float = Field(0.0, ge=0.0, le=100.0)
    dominant_stressor: str = "none"
    water_contribution: float = 0.0
    thermal_contribution: float = 0.0
    vigor_contribution: float = 0.0
    stage_ky: float = 0.45
    condition: str = "no_stress"


# ── Yield Gap Result ───────────────────────────────────────────────────────


class YieldGapResult(BaseModel):
    """Yield potential utilization (FAO-33 Doorenbos-Kassam)."""
    yield_utilization_pct: float = Field(100.0, ge=0.0, le=100.0)
    predicted_yield_kg_ha: float | None = None
    baseline_yield_kg_ha: float | None = None
    dominant_loss_stage: str = ""
    confidence: str = "medium"


# ── Phenology Progress Result ─────────────────────────────────────────────


class PhenologyProgressResult(BaseModel):
    """GDD-based phenology progress vs expected curve."""
    gdd_accumulated: float = 0.0
    current_stage: str = ""
    progress_pct: float = 0.0
    days_to_next_stage: float | None = None
    deviation: str = "on_track"


# ── WUE Result ─────────────────────────────────────────────────────────────


class WUEResult(BaseModel):
    """Water Use Efficiency (conditional on irrigation data)."""
    wue_kg_m3: float | None = None
    status: str = "suppressed"  # operational | advisory | suppressed
    trend: str = "stable"


# ── Compaction Risk Result ─────────────────────────────────────────────────


class CompactionRiskResult(BaseModel):
    """Compaction risk assessment — NOT a diagnosis. Field verification required."""
    risk_level: str          # low | moderate | high | very_high
    risk_score: float        # 0-100
    susceptibility_score: float
    contributing_factors: list[str] = []
    moisture_warning: bool = False
    vigor_concern: bool = False
    traffic_exposure: str = "unknown"
    advisory: str            # i18n key
    requires_field_verification: bool = True
    data_fidelity: str = "regional_proxy"


# ── CropRequirements (irrigation + NPK, embedded as Properties) ────────────


class CropRequirements(BaseModel):
    """Agronomic requirements derived from the water balance.

    Embedded as Properties in CropHealthAssessment (not a standalone entity).
    """
    irrigation_mm: float | None = None
    water_deficit_mm: float | None = None


# ── CropHealthAssessment (NGSI-LD output entity) ─────────────────────────────


class CropHealthAssessment(BaseModel):
    """Full crop health assessment — maps to NGSI-LD CropHealthAssessment entity."""
    parcel_id: str
    assessed_at: datetime
    cwsi: CWSIResult | None = None
    mds: MDSResult | None = None
    water_balance: WaterBalanceResult | None = None
    thermal: ThermalStressResult | None = None
    vigor: VigorResult | None = None
    composite_stress: CompositeStressResult | None = None
    yield_gap: YieldGapResult | None = None
    phenology_progress: PhenologyProgressResult | None = None
    wue: WUEResult | None = None
    vhi: VHIResult | None = None
    vhi_climatology_window: VHIClimatologyWindow | None = None
    sar: SARResult | None = None
    compaction_risk: CompactionRiskResult | None = None
    overall_severity: Severity = Severity.LOW
    recommended_action: RecommendedAction = RecommendedAction.NO_ACTION
    phenology_source: str = "default"
    data_fidelity: str = "regional_proxy"  # onsite_calibrated | local_proxy | regional_proxy | modeled_opendata
    # Frozen keel-contract meteo fidelity vocab (resolve_meteo_context):
    # iot_sensor > zone_weather > parcel_weather > regional_proxy > unavailable. SEPARATE from
    # data_fidelity (engine vocab) — do not conflate.
    meteo_fidelity: str = "unavailable"
    # Season start (ISO date) — surfaced as keel-contract seasonStart.
    season_start: str | None = None
    soil_ph: float | None = None
    soil_ec: float | None = None
    soil_moisture_pct: float | None = None
    soil_temperature_c: float | None = None
    # ── Phenological context (persisted for historical queries) ──
    crop_species: str | None = None
    crop_name: str | None = None
    variety_name: str | None = None
    phenology_stage: str | None = None
    gdd_accumulated: float | None = None
    kc: float | None = None
    management: str | None = None
    # ── Soil integration fields ──
    soil_water_balance: SoilWaterBalanceResult | None = None
    waterlogging_risk: WaterloggingRiskResult | None = None
    soil_properties: SoilProperties | None = None
    # The single water-stress level (water_stress_level.resolve_indicator).
    water_stress_indicator: WaterStressIndicator | None = None
    # Where the stage flags behind the level came from: "gdd" (GDD-derived stage) or
    # "gdd_ndvi" (post-maturity: GDD gate plus NDVI end of season); None = no stage flags.
    water_stress_phase_basis: Literal["gdd", "gdd_ndvi"] | None = None
    # Stage flags behind the level (internal; never serialised): zones re-resolve their
    # level with them once the parcel balance exists.
    water_stress_stage_flags: StageWaterFlags | None = None
    # ── Zone (management-zone) context ──
    # When set, the assessment represents one level of the parcel's current zoning
    # (an ``AgriManagementZone``) and is serialised via ``to_zone_ngsi_ld`` under the SEPARATE
    # ``CropHealthZoneAssessment`` type. ``None`` → parcel-level rollup (legacy).
    zone_id: str | None = None
    zone_geometry: dict | None = None
    # Full ``AgriManagementZone`` URN of the zone; required to serialise a zone
    # entity (``hasAgriManagementZone``).
    zone_urn: str | None = None
    # Zone entities: where each input came from (``zone_specific`` / ``parcel_inherited``
    # / ``unavailable``), plus the zonation version and rank the assessment used.
    input_fidelity: dict[str, str] | None = None
    zone_version: str | None = None
    zone_rank: int | None = None
    # Level code of the current-zoning zone ("high"/"medium"/"low"/"critical"); None otherwise.
    zone_level: str | None = None
    # Zone terrain wetness (hydrology TWI stats); None when the zone has none.
    twi_mean: float | None = None
    wet_fraction: float | None = None
    wetness_class: str | None = None
    # Parcel rollup only (zonal mode): the worst zone and the stress spread across zones.
    worst_zone_id: str | None = None
    worst_zone_rank: int | None = None
    zone_spread: float | None = None
    crop_requirements: CropRequirements | None = None
    # "rainfed" | "irrigated" when the crop or the parcel declares it; None = not known.
    irrigation_regime: Literal["rainfed", "irrigated"] | None = None
    soil_suitability: "SoilSuitability | None" = None
    # Parcel-level only: never serialised on zone entities.
    water_stress: WaterStress | None = None
    # Soil-moisture index from under-panel (park-owned) sensors; set only when computable.
    under_panel_water_stress: WaterStress | None = None

    def to_ngsi_ld(self) -> dict[str, Any]:
        """Serialise to NGSI-LD entity payload."""
        date_str = self.assessed_at.strftime("%Y%m%d")
        entity: dict[str, Any] = {
            "id": f"urn:ngsi-ld:CropHealthAssessment:{self.parcel_id}-{date_str}",
            "type": "CropHealthAssessment",
            "hasAgriParcel": {
                "type": "Relationship",
                "object": f"urn:ngsi-ld:AgriParcel:{self.parcel_id}",
            },
            "assessedAt": {
                "type": "Property",
                "value": self.assessed_at.isoformat(),
            },
            "overallSeverity": {
                "type": "Property",
                "value": self.overall_severity.value,
            },
            "recommendedAction": {
                "type": "Property",
                "value": self.recommended_action.value,
            },
            "phenologySource": {
                "type": "Property",
                "value": self.phenology_source,
            },
        }
        if self.irrigation_regime is not None:
            entity["irrigationRegime"] = {"type": "Property", "value": self.irrigation_regime}
        if self.cwsi:
            entity["cwsiValue"] = {"type": "Property", "value": round(self.cwsi.cwsi, 4)}
            entity["vpdKpa"] = {"type": "Property", "value": round(self.cwsi.vpd_kpa, 4)}
            entity["cwsiDataFidelity"] = {"type": "Property", "value": self.cwsi.data_fidelity}
            entity["cwsiTempSource"] = {"type": "Property", "value": self.cwsi.temp_source}
            if self.cwsi.lst_sensing_date:
                entity["cwsiLstDate"] = {"type": "Property", "value": self.cwsi.lst_sensing_date}
        if self.mds:
            entity["mdsSeverity"] = {"type": "Property", "value": self.mds.severity.value}
            entity["mdsValue"] = {"type": "Property", "value": round(self.mds.mds_um, 2)}
            entity["mdsRatio"] = {"type": "Property", "value": round(self.mds.ratio, 3)}
        if self.water_balance:
            entity["waterBalanceDeficit"] = {
                "type": "Property",
                "value": round(self.water_balance.balance_mm, 2),
                "unitCode": "MMT",
            }
        if self.thermal:
            entity["thermalCondition"] = {"type": "Property", "value": self.thermal.condition}
            entity["thermalSeverity"] = {"type": "Property", "value": self.thermal.severity}
            entity["thermalDataFidelity"] = {"type": "Property", "value": self.thermal.data_fidelity}
        if self.vigor:
            entity["vigorIndex"] = {"type": "Property", "value": round(self.vigor.vigor_index, 3)}
            entity["vigorCondition"] = {"type": "Property", "value": self.vigor.condition}
            entity["vigorIndexUsed"] = {"type": "Property", "value": self.vigor.index_used}
            entity["growthAnomaly"] = {"type": "Property", "value": round(self.vigor.growth_anomaly, 3)}
            entity["vigorDataFidelity"] = {"type": "Property", "value": self.vigor.data_fidelity}
        if self.composite_stress:
            entity["compositeStressIndex"] = {"type": "Property", "value": self.composite_stress.composite_index}
            entity["dominantStressor"] = {"type": "Property", "value": self.composite_stress.dominant_stressor}
            entity["compositeWaterContribution"] = {"type": "Property", "value": round(self.composite_stress.water_contribution, 2)}
            entity["compositeThermalContribution"] = {"type": "Property", "value": round(self.composite_stress.thermal_contribution, 2)}
            entity["compositeVigorContribution"] = {"type": "Property", "value": round(self.composite_stress.vigor_contribution, 2)}
            entity["compositeStageKy"] = {"type": "Property", "value": self.composite_stress.stage_ky}
        if self.vhi:
            if self.vhi.vhi is not None:
                entity["vhi"] = {"type": "Property", "value": self.vhi.vhi}
            if self.vhi.vci is not None:
                entity["vci"] = {"type": "Property", "value": self.vhi.vci}
            if self.vhi.tci is not None:
                entity["tci"] = {"type": "Property", "value": self.vhi.tci}
            if self.vhi.asi_pct is not None:
                entity["asiPct"] = {"type": "Property", "value": self.vhi.asi_pct, "unitCode": "P1"}
            entity["tciSource"] = {"type": "Property", "value": self.vhi.tci_source}
        if self.yield_gap:
            entity["yieldUtilizationPct"] = {"type": "Property", "value": self.yield_gap.yield_utilization_pct}
            entity["yieldGapConfidence"] = {"type": "Property", "value": self.yield_gap.confidence}
            if self.yield_gap.predicted_yield_kg_ha is not None:
                entity["predictedYieldKgHa"] = {"type": "Property", "value": self.yield_gap.predicted_yield_kg_ha}
            if self.yield_gap.baseline_yield_kg_ha is not None:
                entity["baselineYieldKgHa"] = {"type": "Property", "value": self.yield_gap.baseline_yield_kg_ha}
        if self.wue:
            entity["wueStatus"] = {"type": "Property", "value": self.wue.status}
            if self.wue.wue_kg_m3 is not None:
                entity["wueKgM3"] = {"type": "Property", "value": self.wue.wue_kg_m3}
            entity["wueBiomassKg"] = {"type": "Property", "value": self.wue.biomass_estimated_kg}
            entity["wueWaterAppliedMm"] = {"type": "Property", "value": self.wue.water_applied_mm}
            entity["wueTrend"] = {"type": "Property", "value": self.wue.trend}
        if self.compaction_risk:
            entity["compactionRiskLevel"] = {"type": "Property", "value": self.compaction_risk.risk_level}
            entity["compactionRiskScore"] = {"type": "Property", "value": self.compaction_risk.risk_score}
            entity["compactionSusceptibilityScore"] = {"type": "Property", "value": self.compaction_risk.susceptibility_score}
            # No factors: absent (the broker refuses an empty array; cleared on publish).
            if self.compaction_risk.contributing_factors:
                entity["compactionRiskFactors"] = {"type": "Property",
                                                   "value": list(self.compaction_risk.contributing_factors)}
            entity["compactionMoistureWarning"] = {"type": "Property", "value": self.compaction_risk.moisture_warning}
            entity["compactionVigorConcern"] = {"type": "Property", "value": self.compaction_risk.vigor_concern}
            entity["compactionRequiresVerification"] = {"type": "Property", "value": self.compaction_risk.requires_field_verification}
            entity["compactionAdvisory"] = {"type": "Property", "value": self.compaction_risk.advisory}
        if self.sar:
            entity["sarIsFlooded"] = {"type": "Property", "value": self.sar.is_flooded}
            entity["sarFloodStage"] = {"type": "Property", "value": self.sar.flood_stage}
            entity["sarSurfaceMoisture"] = {"type": "Property", "value": self.sar.surface_moisture_index}
            entity["sarWaterloggingRisk"] = {"type": "Property", "value": self.sar.waterlogging_risk}
            entity["sarDataFidelity"] = {"type": "Property", "value": self.sar.data_fidelity}
        entity["dataFidelity"] = {"type": "Property", "value": self.data_fidelity}
        if self.crop_species is not None:
            entity["cropSpecies"] = {"type": "Property", "value": self.crop_species}
        if self.crop_name is not None:
            entity["cropName"] = {"type": "Property", "value": self.crop_name}
        if self.variety_name is not None:
            entity["varietyName"] = {"type": "Property", "value": self.variety_name}
        if self.phenology_stage is not None:
            entity["phenologyStage"] = {"type": "Property", "value": self.phenology_stage}
        if self.phenology_progress is not None:
            if self.phenology_progress.deviation is not None:
                entity["phenologyDeviation"] = {"type": "Property", "value": self.phenology_progress.deviation}
            if self.phenology_progress.progress_pct is not None:
                entity["stageProgressPct"] = {
                    "type": "Property",
                    "value": round(self.phenology_progress.progress_pct, 1),
                    "unitCode": "P1",
                }
        if self.meteo_fidelity is not None:
            entity["meteoFidelity"] = {"type": "Property", "value": self.meteo_fidelity}
        if self.season_start is not None:
            entity["seasonStart"] = {"type": "Property", "value": self.season_start}
        if self.gdd_accumulated is not None:
            entity["gddAccumulated"] = {"type": "Property", "value": self.gdd_accumulated, "unitCode": "DD"}
        if self.kc is not None:
            entity["kc"] = {"type": "Property", "value": self.kc}
        if self.management is not None:
            entity["management"] = {"type": "Property", "value": self.management}
        if self.soil_properties and self.soil_properties.has_data:
            sp = self.soil_properties
            entity["soilSandPct"] = {"type": "Property", "value": sp.sand_pct, "unitCode": "P1"}
            entity["soilClayPct"] = {"type": "Property", "value": sp.clay_pct, "unitCode": "P1"}
            entity["soilFieldCapacity"] = {"type": "Property", "value": sp.field_capacity}
            entity["soilWiltingPoint"] = {"type": "Property", "value": sp.wilting_point}
            entity["soilKsatMmH"] = {"type": "Property", "value": sp.ksat_mm_h, "unitCode": "MMH"}
            entity["soilScsGroup"] = {"type": "Property", "value": sp.scs_hydrologic_group}
            entity["soilTexture"] = {"type": "Property", "value": sp.usda_texture_class}
            entity["soilDataSource"] = {"type": "Property", "value": sp.source}
        if self.soil_water_balance:
            swb = self.soil_water_balance
            entity["soilWaterMm"] = {"type": "Property", "value": swb.sw_mm, "unitCode": "MMT"}
            entity["soilAWCmm"] = {"type": "Property", "value": swb.awc_mm, "unitCode": "MMT"}
            entity["soilWaterRatio"] = {"type": "Property", "value": round(swb.sw_ratio, 3)}
            entity["soilWaterConfidence"] = {"type": "Property", "value": swb.soil_moisture_confidence}
            entity["soilStressLevel"] = {"type": "Property", "value": swb.stress_level}
            # FAO-56 extensions
            entity["soilRAWmm"] = {"type": "Property", "value": swb.raw_mm, "unitCode": "MMT"}
            entity["depletionFractionP"] = {"type": "Property", "value": swb.depletion_fraction_p}
            entity["stressCoefficientKs"] = {"type": "Property", "value": round(swb.stress_coefficient_ks, 3)}
            if getattr(swb, "day_flows_known", True):
                entity["actualETmm"] = {"type": "Property", "value": swb.actual_et_mm, "unitCode": "MMT"}
                entity["deepPercolationMm"] = {"type": "Property", "value": swb.deep_percolation_mm, "unitCode": "MMT"}
        if self.waterlogging_risk:
            wlr = self.waterlogging_risk
            entity["waterloggingRiskLevel"] = {"type": "Property", "value": wlr.risk_level}
            entity["waterloggingSaturationHours"] = {"type": "Property", "value": wlr.saturation_hours, "unitCode": "HUR"}
            entity["waterloggingExcessMm"] = {"type": "Property", "value": wlr.excess_mm, "unitCode": "MMT"}
            entity["waterloggingDrainageRateMmH"] = {"type": "Property", "value": wlr.drainage_rate_mm_h, "unitCode": "MMH"}
        if self.soil_ph is not None:
            entity["soilPh"] = {"type": "Property", "value": self.soil_ph}
        if self.soil_ec is not None:
            entity["soilEC"] = {"type": "Property", "value": self.soil_ec, "unitCode": "D10"}
        if self.soil_moisture_pct is not None:
            entity["soilMoisturePct"] = {"type": "Property", "value": self.soil_moisture_pct}
        if self.soil_temperature_c is not None:
            entity["soilTemperatureC"] = {"type": "Property", "value": self.soil_temperature_c}
        if self.crop_requirements:
            cr = self.crop_requirements
            if cr.irrigation_mm is not None:
                entity["irrigationMm"] = {"type": "Property", "value": cr.irrigation_mm, "unitCode": "MMT"}
            if cr.water_deficit_mm is not None:
                entity["waterDeficitMm"] = {"type": "Property", "value": cr.water_deficit_mm, "unitCode": "MMT"}
        if self.soil_suitability and self.soil_suitability.verdict:
            ss = self.soil_suitability
            entity["soilSuitabilityVerdict"] = {"type": "Property", "value": ss.verdict}
            if ss.reason:
                entity["soilSuitabilityReason"] = {"type": "Property", "value": ss.reason}
            if ss.confidence:
                entity["soilSuitabilityConfidence"] = {"type": "Property", "value": ss.confidence}
            if ss.source:
                entity["soilSuitabilitySource"] = {"type": "Property", "value": ss.source}
            # The broker refuses an empty array anywhere in a value (e.g. texture.preferred).
            detail = _without_empty_lists({"ph": ss.ph, "texture": ss.texture, "drainage": ss.drainage})
            if any(v is not None for v in detail.values()):
                entity["soilSuitabilityDetail"] = {"type": "Property", "value": detail}
        if self.water_stress_indicator is not None:
            wi = self.water_stress_indicator
            entity["waterStressLevel"] = {"type": "Property", "value": wi.level}
            entity["waterStressMethod"] = {"type": "Property", "value": wi.method}
            if wi.phase_note is not None:
                entity["waterStressPhaseNote"] = {"type": "Property", "value": wi.phase_note}
            # No sources: absent (the broker refuses an empty array; cleared on publish).
            if wi.source_ids:
                entity["waterStressReferenceSources"] = {"type": "Property", "value": list(wi.source_ids)}
        if self.water_stress_phase_basis is not None:
            entity["waterStressPhaseBasis"] = {"type": "Property", "value": self.water_stress_phase_basis}
        if self.cwsi is not None and self.cwsi.baseline_id is not None:
            entity["cwsiBaselineId"] = {"type": "Property", "value": self.cwsi.baseline_id}
        if self.water_stress is not None:
            ws = self.water_stress
            entity["waterStressFidelity"] = {"type": "Property", "value": ws.fidelity}
            if ws.index is not None:
                entity["waterStressIndex"] = {"type": "Property", "value": ws.index}
            if ws.observed_at is not None:
                entity["waterStressObservedAt"] = {
                    "type": "Property",
                    "value": {
                        "@type": "DateTime",
                        "@value": ws.observed_at.astimezone(timezone.utc).isoformat(),
                    },
                }
            if ws.shade_fraction is not None:
                entity["shadeFraction"] = {"type": "Property", "value": round(ws.shade_fraction, 3)}
                if ws.shade_observed_at is not None:
                    entity["shadeObservedAt"] = {
                        "type": "Property",
                        "value": {
                            "@type": "DateTime",
                            "@value": ws.shade_observed_at.astimezone(timezone.utc).isoformat(),
                        },
                    }
        if self.under_panel_water_stress is not None and self.under_panel_water_stress.index is not None:
            up = self.under_panel_water_stress
            entity["underPanelWaterStressIndex"] = {"type": "Property", "value": up.index}
            entity["underPanelWaterStressFidelity"] = {"type": "Property", "value": up.fidelity}
            if up.observed_at is not None:
                entity["underPanelWaterStressObservedAt"] = {
                    "type": "Property",
                    "value": {
                        "@type": "DateTime",
                        "@value": up.observed_at.astimezone(timezone.utc).isoformat(),
                    },
                }
        # Id and rank travel together: the upsert merges attributes, so one without the
        # other would leave a stale partner naming a different zone.
        if self.worst_zone_id is not None and self.worst_zone_rank is not None:
            entity["nkz:worstZoneId"] = {"type": "Property", "value": self.worst_zone_id}
            entity["nkz:worstZoneRank"] = {"type": "Property", "value": self.worst_zone_rank}
            if self.zone_spread is not None:
                entity["nkz:zoneSpread"] = {"type": "Property", "value": self.zone_spread}
        return entity

    def to_zone_ngsi_ld(self) -> dict[str, Any]:
        """Serialise as a ``CropHealthZoneAssessment`` (per-zone).

        Uses a DISTINCT type so legacy ``CropHealthAssessment`` consumers
        (phenology-status, listing, SP2 action-rules) never receive zone
        entities. Reuses ``to_ngsi_ld`` for all measurement attributes +
        envelope, then overrides id/type and adds the zone relationship.
        """
        entity = self.to_ngsi_ld()
        # The RDI note is a parcel-level attribute; zone entities are never stale-cleared.
        for attr in ("waterStressPhaseNote", "waterStressIndex", "waterStressFidelity", "waterStressObservedAt", "shadeFraction", "shadeObservedAt",
                     "underPanelWaterStressIndex", "underPanelWaterStressFidelity",
                     "underPanelWaterStressObservedAt"):
            entity.pop(attr, None)
        date_str = self.assessed_at.strftime("%Y%m%d")
        zone = self.zone_id or "parcel"
        entity["id"] = (
            f"urn:ngsi-ld:CropHealthZoneAssessment:{self.parcel_id}-{zone}-{date_str}"
        )
        entity["type"] = "CropHealthZoneAssessment"
        # Zones are the levels of the current zoning (resolve_zones), each with its
        # AgriManagementZone id; a zone entity without it would point at nothing.
        if not self.zone_urn:
            raise ValueError(f"zone assessment {self.parcel_id}/{zone} has no AgriManagementZone URN")
        entity["hasAgriManagementZone"] = {
            "type": "Relationship",
            "object": self.zone_urn,
        }
        entity["zoneId"] = {"type": "Property", "value": zone}
        if self.input_fidelity:
            entity["nkz:inputFidelity"] = {"type": "Property", "value": dict(self.input_fidelity)}
        if self.twi_mean is not None:
            entity["nkz:twiMean"] = {"type": "Property", "value": self.twi_mean}
        if self.wet_fraction is not None:
            entity["nkz:wetFraction"] = {"type": "Property", "value": self.wet_fraction}
        if self.wetness_class is not None:
            entity["nkz:wetnessClass"] = {"type": "Property", "value": self.wetness_class}
        if self.zone_version is not None:
            entity["nkz:zoneVersion"] = {"type": "Property", "value": self.zone_version}
        if self.zone_level is not None:
            entity["nkz:zoneLevel"] = {"type": "Property", "value": self.zone_level}
            if self.zone_version is not None:
                entity["nkz:zoningRunId"] = {"type": "Property", "value": self.zone_version}
        if self.zone_rank is not None:
            entity["nkz:zoneRank"] = {"type": "Property", "value": self.zone_rank}
        return entity


# ── AgriCrop (FIWARE Smart Data Model) ─────────────────────────────────────


class AgriCrop(BaseModel):
    """AgriCrop entity — crop planted on a parcel with sowing/harvest metadata.

    Maps to FIWARE Smart Data Model: dataModel.Agrifood/AgriCrop
    """
    parcel_id: str
    season: str | None = None  # e.g. "2025-2026"
    category: str = "sowing"
    planting_date: str | None = None     # ISO date "YYYY-MM-DD"
    harvest_date: str | None = None
    variety: str | None = None
    species: str | None = None
    eppo_code: str | None = None
    seeding_rate_kg_ha: float | None = None
    input_method: str = "pending"        # isobus_automated | mobile_app | manual_web | pending

    def to_ngsi_ld(self) -> dict[str, Any]:
        """Serialise to NGSI-LD entity payload using FIWARE-strict hasAgriParcel."""
        entity_id = f"urn:ngsi-ld:AgriCrop:{self.parcel_id}-{self.season or 'pending'}"
        entity: dict[str, Any] = {
            "id": entity_id,
            "type": "AgriCrop",
            "hasAgriParcel": {
                "type": "Relationship",
                "object": f"urn:ngsi-ld:AgriParcel:{self.parcel_id}",
            },
            "category": {"type": "Property", "value": self.category},
        }
        if self.planting_date is not None:
            entity["plantingDate"] = {"type": "Property", "value": self.planting_date}
        if self.harvest_date is not None:
            entity["harvestDate"] = {"type": "Property", "value": self.harvest_date}
        if self.variety is not None:
            entity["variety"] = {"type": "Property", "value": self.variety}
        if self.species is not None:
            entity["species"] = {"type": "Property", "value": self.species}
        if self.eppo_code is not None:
            entity["eppoCode"] = {"type": "Property", "value": self.eppo_code}
        if self.seeding_rate_kg_ha is not None:
            entity["seedingRate"] = {
                "type": "Property",
                "value": self.seeding_rate_kg_ha,
                "unitCode": "KGM",
            }
        entity["inputMethod"] = {"type": "Property", "value": self.input_method}
        return entity

    @classmethod
    def from_ngsi_ld(cls, entity: dict) -> "AgriCrop":
        """Parse from Orion-LD keyValues response."""
        parcel = ""
        has_parcel = entity.get("hasAgriParcel")
        if isinstance(has_parcel, dict):
            parcel = has_parcel.get("object", "").replace("urn:ngsi-ld:AgriParcel:", "")
        elif isinstance(has_parcel, str):
            parcel = has_parcel.replace("urn:ngsi-ld:AgriParcel:", "")

        entity_id = entity.get("id", "")
        season = entity_id.split(":")[-1] if ":" in entity_id else None

        return cls(
            parcel_id=parcel,
            season=season,
            category=entity.get("category", "sowing"),
            planting_date=entity.get("plantingDate"),
            harvest_date=entity.get("harvestDate"),
            variety=entity.get("variety"),
            species=entity.get("species"),
            eppo_code=entity.get("eppoCode"),
            seeding_rate_kg_ha=entity.get("seedingRate"),
            input_method=entity.get("inputMethod", "pending"),
        )


# ── F4: Crop Context from BioOrchestrator ────────────────────────────────────


class CropInfo(BaseModel):
    eppo: str = "unknown"
    name: str | None = None
    scientific_name: str | None = None


class VarietyInfo(BaseModel):
    name: str | None = None
    uri: str | None = None


class SeasonInfo(BaseModel):
    start: str | None = None
    end: str | None = None
    gdd_accumulated: float | None = None
    current_stage: str | None = None


class PhenologyInfo(BaseModel):
    stage: str | None = None
    stage_gdd_min: float | None = None
    stage_gdd_max: float | None = None
    kc: float | None = None
    ky: float | None = None
    d1: float | None = None
    d2: float | None = None
    mds_ref: float | None = None
    base_temp: float | None = None


class SoilActual(BaseModel):
    ph: float | None = None
    texture: str | None = None
    awc_mm: float | None = None
    organic_matter_pct: float | None = None
    bulk_density_g_cm3: float | None = None
    depth_cm: str | None = None  # horizon range e.g. "0-5" from bioorch/soil module
    source: str = "unavailable"
    data_available: bool = False


def _without_empty_lists(value: Any) -> Any:
    """Drop object keys whose value is an empty list, at any depth (absent = none)."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            v = _without_empty_lists(v)
            if v != []:
                out[k] = v
        return out
    if isinstance(value, list):
        return [_without_empty_lists(v) for v in value]
    return value


class SoilSuitability(BaseModel):
    # C.5 graded verdict (from bioorch assess_soil_suitability)
    verdict: str | None = None        # suitable|marginal|unsuitable|unknown
    reason: str | None = None
    confidence: str | None = None
    source: str | None = None
    ph: dict | None = None
    texture: dict | None = None
    drainage: dict | None = None
    # legacy binary (compute_soil_suitability) — kept during Expand, removed in a later Contract PR
    ph_match: bool | None = None
    texture_match: bool | None = None
    awc_sufficient: bool | None = None
    overall: str | None = None
    warnings: list[str] = []


class SoilRequirements(BaseModel):
    ph_min: float | None = None
    ph_max: float | None = None
    textures: list[str] = []
    drainage: list[str] | str | None = None
    depth_min_cm: float | None = None
    salinity_max_ds_m: float | None = None


class SoilSection(BaseModel):
    requirements: SoilRequirements | None = None
    actual: SoilActual | None = None
    suitability: SoilSuitability | None = None


class SoilSensors(BaseModel):
    available: bool = False
    last_reading: str | None = None
    ph: float | None = None
    ec_ds_m: float | None = None
    moisture_pct: float | None = None
    temperature_c: float | None = None


class CropContext(BaseModel):
    parcel_id: str
    crop: CropInfo = CropInfo()
    variety: VarietyInfo | None = None
    management: str | None = None
    season: SeasonInfo = SeasonInfo()
    phenology: PhenologyInfo | None = None
    thermal_limits: dict | None = None
    soil: SoilSection = SoilSection()
    soil_sensors: SoilSensors | None = None
    phenology_source: str = "default"
    match_level: str = "none"
    provenance: dict | None = None


# ── StageTable (GDD thresholds with crop parameters) ───────────────────────


class StageTable(BaseModel):
    """Phenological stage thresholds with GDD computation parameters per crop.

    stages: {stage_name: (gdd_min, gdd_max)} for derive_stage_from_gdd.
    base_temp: Base temperature for GDD computation (e.g. 10°C maize, 4°C wheat).
    upper_cutoff: Maximum temperature cap before averaging (e.g. 30°C maize).
    gdd_method: Method identifier ('simple_avg_capped' by default; the cereal
        calendar declares 'aquacrop_m3').
    stage_bbch: {stage_name: (bbch_from, bbch_to)} when the source declares it.
    model / calibration / validation / sources / origin: provenance of the
        table, present only for the cereal calendar (None otherwise).
    unread: the table could not be read; the crop may have one.
    """
    stages: dict[str, tuple[float, float]] = Field(default_factory=dict)
    base_temp: float = 10.0
    upper_cutoff: float | None = 30.0
    gdd_method: str = "simple_avg_capped"
    stage_bbch: dict[str, tuple[int, int]] = Field(default_factory=dict)
    model: dict | None = None
    calibration: dict | None = None
    validation: dict | None = None
    sources: list[dict] | None = None
    origin: str | None = None
    unread: bool = False

    def __bool__(self) -> bool:
        """False without stages: the crop has no sourced table, so no degree days and no stage."""
        return bool(self.stages)
