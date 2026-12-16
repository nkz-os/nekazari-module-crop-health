/** One served CWSI baseline of `phenology-params.water_stress_reference` (bioorch). */
export interface WaterStressBaseline {
  id: string;
  cultivar?: string;
  condition?: string;
  a0C: number;
  a1CPerKpa: number;
  upper: { form: string; valueC?: number; a0C?: number; a1CPerKpa?: number };
  valid?: Record<string, unknown>;
  site?: string;
  sourceId: string;
  ref?: string;
  assumption?: string;
}

/** Citation text of one source id of the reference (bioorch `water_stress_reference.citations`). */
export interface WaterStressCitation {
  sourceId: string;
  text: string;
  url?: string | null;
}

export interface WaterStressReference {
  baselines: WaterStressBaseline[];
  stages?: Record<string, unknown>;
  sourceIds?: string[];
  citations?: WaterStressCitation[];
}

/** Structured attribution of a source (bioorch `get_attributions`). */
export interface SourceAttribution {
  source_id: string;
  text: string;
  url?: string;
  attribution_url?: string;
}

export interface PhenologyParams {
  kc?: number;
  d1?: number;
  d2?: number;
  water_stress_reference?: WaterStressReference | null;
  attributions?: SourceAttribution[];
  mds_ref?: number;
  match_level?: string;
  stage?: string;
  provenance?: {
    short?: string;
    doi?: string;
    author?: string;
    year?: number;
    conditions?: string;
  };
}

export interface TrendPoint {
  date: string;
  cwsi?: number;
  mds?: number;
  balance?: number;
}

/** One point of `/assessments/history`; attributes the assessment lacks come back as null. */
export interface HistoryPoint {
  date: string;
  cwsi?: number | null;
  mds?: number | null;
  balance?: number | null;
  composite?: number | null;
  severity?: string | null;
  /** Water-stress level resolved by the backend that day; absent on older assessments. */
  waterStressLevel?: string | null;
}

export interface CorrelationPoint {
  date: string;
  ndvi?: number;
  cwsi?: number;
}

export interface CorrelationStats {
  n: number;
  r2: number | null;
  slope: number | null;
  intercept: number | null;
}

export interface AssessmentData {
  id?: string;
  parcelId?: string;
  parcelName?: string;
  cwsiValue?: number;
  mdsValue?: number;
  mdsSeverity?: string;
  waterBalanceDeficit?: number;
  overallSeverity: string;
  recommendedAction: string;
  phenologySource: string;
  assessedAt: string;
  compositeStressIndex?: number;
  dominantStressor?: string;
  compositeStress?: {
    index?: number;
    dominantStressor?: string;
    waterContribution?: number;
    thermalContribution?: number;
    vigorContribution?: number;
    stageKy?: number;
  };
  yieldUtilizationPct?: number;
  yieldGapConfidence?: string;
  thermalCondition?: string;
  thermalSeverity?: string;
  thermalDataFidelity?: string;
  vigorIndex?: number;
  vigorCondition?: string;
  growthAnomaly?: number;
  vigorIndexUsed?: string;
  vigorDataFidelity?: string;
  dataFidelity?: string;
  worstZoneRank?: number | null;
  worstZoneId?: string | null;
  zoneSpread?: number | null;
  wueStatus?: string;
  wueKgM3?: number;
  wueBiomassKg?: number;
  wueWaterAppliedMm?: number;
  wueTrend?: string;
  species?: string;
  cropSpecies?: string;
  cropName?: string;
  varietyName?: string;
  phenologyDeviation?: string;
  stageProgressPct?: number;
  gddAccumulated?: number;
  phenologyStage?: string;
  vhi?: { vhi?: number; vci?: number; tci?: number; asiPct?: number; tciSource?: string };
  sar?: {
    isFlooded?: boolean;
    floodStage?: string;
    surfaceMoistureIndex?: number;
    waterloggingRisk?: string;
    dataFidelity?: string;
  };
  compactionRisk?: {
    level?: string;
    score?: number;
    susceptibilityScore?: number;
    factors?: string[];
    moistureWarning?: boolean;
    vigorConcern?: boolean;
    requiresVerification?: boolean;
    advisory?: string;
  };
  soilSensors?: { ph?: number; ec?: number; moisturePct?: number; temperatureC?: number };
  /** Crop coefficient of the assessed day; null when the crop has no curve. */
  kc?: number | null;
  /** Why there is no soil water balance. */
  soilWaterReason?: 'no_crop_coefficient' | 'sowing_unknown' | 'coefficient_unavailable' | null;
  management?: string;
  soilProperties?: {
    sandPct?: number;
    clayPct?: number;
    fieldCapacity: number;
    wiltingPoint: number;
    ksatMmH: number;
    scsHydrologicGroup: string;
    usdaTextureClass: string;
    source: string;
    hasData: boolean;
  };
  /** Resolved by the backend; absent on assessments written before the single level existed. */
  waterStressLevel?: 'none' | 'mild' | 'moderate' | 'high' | 'no_data' | 'not_needed' | null;
  /** Of the parcel's crop (or of the parcel); absent or null when it is not known. */
  irrigationRegime?: 'rainfed' | 'irrigated' | null;
  waterStressMethod?: 'cwsi_sensor' | 'balance' | 'none' | null;
  waterStressPhaseNote?: 'rdi' | null;
  waterStressReferenceSources?: string[] | null;
  /** How the phase flags were determined: GDD stage, or GDD stage plus NDVI end of season. */
  waterStressPhaseBasis?: 'gdd' | 'gdd_ndvi' | null;
  /** Id of the CWSI baseline used (one of `water_stress_reference.baselines`). */
  cwsiBaselineId?: string | null;
  vpdKpa?: number | null;
  waterStressIndex?: number | null;
  waterStressFidelity?: 'iot_sensor' | 'parcel_weather' | 'regional_proxy' | 'unavailable' | null;
  waterStressObservedAt?: string | null;
  underPanelWaterStressIndex?: number | null;
  underPanelWaterStressFidelity?: 'iot_sensor' | 'parcel_weather' | 'regional_proxy' | 'unavailable' | null;
  underPanelWaterStressObservedAt?: string | null;
  soilWaterMm?: number;
  soilAWCmm?: number;
  soilWaterRatio?: number;
  soilWaterBalance?: {
    swMm?: number;
    awcMm?: number;
    swRatio?: number;
    stressLevel?: string;
    soilMoistureConfidence?: string;
    stressCoefficientKs?: number;
    actualETmm?: number;
    deepPercolationMm?: number;
    depletionFractionP?: number;
  };
  waterloggingRiskLevel?: string;
  waterloggingSaturationHours?: number;
  waterloggingRisk?: {
    riskLevel?: string;
    saturationHours?: number;
    excessMm?: number;
    drainageRateMmH?: number;
  };
  soilSuitability?: {
    verdict: 'suitable' | 'marginal' | 'unsuitable' | 'unknown';
    reason?: string | null;
    confidence?: 'high' | 'medium' | 'low' | null;
    source?: string | null;
    detail?: {
      ph?: Record<string, unknown> | null;
      texture?: Record<string, unknown> | null;
      drainage?: Record<string, unknown> | null;
    } | null;
  } | null;
}

export interface ZoneAssessmentData extends AssessmentData {
  zoneId: string;
  zoneUrn?: string;
  geometry?: {
    type: string;
    coordinates: number[][][] | number[][][][];
  };
  sensorNearby?: boolean;
  differsFromParcel?: boolean;
  inputFidelity?: Record<string, string>;
  zoneRank?: number | null;
  zoneLevel?: string | null;
  zoneVersion?: string | number | null;
  wetnessClass?: 'drained' | 'balanced' | 'wet' | null;
}

export interface ZonesResponse {
  zones: ZoneAssessmentData[];
  isWholeParcel: boolean;
  parcelValues: Partial<
    Pick<AssessmentData, 'cwsiValue' | 'compositeStressIndex' | 'vigorIndex' | 'overallSeverity'>
  >;
}

export type CropStatus = 'active' | 'none' | 'unknown';
export type Freshness = 'none' | 'fresh' | 'aging' | 'stale';

export interface NextJob {
  kind: 'irrigate' | 'sow' | 'treat' | 'harvest' | 'pending_assessment' | 'none_until' | 'monitor_satellite';
  when: 'today' | string | null;
  detail: Record<string, unknown>;
}

export interface Surprise {
  code: string;
  detail: Record<string, unknown>;
}

export interface PlannedCrop {
  species: string;
  names?: Record<string, string>;
  sowingDate?: string | null;
}

export interface ParcelSummary {
  parcelId: string;
  parcelName?: string;
  cropName?: string;
  phenologyStage?: string;
  areaHa?: number;
  overallSeverity?: string;
  cwsiValue?: number;
  vigorIndex?: number;
  assessedAt?: string;
  hasData: boolean;
  healthIndicator?: string;
  sourcesActive?: number;
  sourcesDegraded?: number;
  sourcesDown?: number;
  cropStatus: CropStatus;
  freshness: Freshness;
  stale: boolean;
  nextJob: NextJob | null;
  /** Every task, most urgent first; `monitor_satellite` (lowest priority) is only here, never `nextJob`. */
  jobs?: NextJob[];
  surprise: Surprise | null;
  plannedCrop: PlannedCrop | null;
  lastAssessment: { assessedAt: string; cropName?: string } | null;
}

export interface DiseaseRisk {
  disease: string;
  crop: string;
  risk_level: string;
  conditions: string;
  confidence: string;
  lwd_method?: string;
  source_model?: string;
  recommended_action: string;
  parcelId?: string;
}

export interface PhenologyStageProjection {
  stage: string;
  current?: boolean;
  reached?: boolean;
  gddMin?: number;
  gddMax?: number;
  projectedDate?: string;
  projectedEnd?: string;
  /** BBCH range of the stage; only on cereal-calendar tables. */
  bbchFrom?: number;
  bbchTo?: number;
}

export interface PhenologyModel {
  id?: string;
  cultivar?: string;
  version?: string;
}

export interface PhenologyCalibration {
  status?: string;
  scheme?: string;
  /** Region name, or an object carrying one. */
  region?: string | { name?: string; id?: string } | null;
  version?: string;
}

export type PhenologyComparisonKey = 'emergence' | 'heading' | 'maturity' | 'harvest';

/** Error of the engine against observed dates; the sign is engine minus observed (negative = engine early). */
export interface PhenologyErrorMetric {
  n: number;
  bias_days: number;
  mae_days: number;
  p10_days: number;
  p90_days: number;
}

export interface PhenologyValidationDataset {
  name: string;
  seasons: number[];
  sheets?: number;
  country?: string;
  [extra: string]: unknown;
}

export interface PhenologyValidation {
  status?: 'measured' | 'not_validated' | string;
  version?: string;
  sign?: string;
  dataset?: PhenologyValidationDataset;
  comparisons?: Record<string, { engine?: string; observed?: string }>;
  groups?: Record<string, Partial<Record<PhenologyComparisonKey, PhenologyErrorMetric>>>;
}

export interface PhenologySource {
  short?: string;
  detail?: string;
}

export type PhenologyMilestoneKey = 'emergence' | 'flowering_start' | 'senescence_start' | 'maturity';

export interface PhenologyMilestone {
  gdd?: number;
  status: 'reached' | 'projected' | 'unavailable' | string;
  date?: string;
  date_p10?: string;
  date_p50?: string;
  date_p90?: string;
  n_members?: number;
  reason?: string;
}

export interface PhenologyObservation {
  date: string;
  bbch: string;
  stage: string | null;
  modelStageOnDate: string | null;
  milestone: string | null;
  /** Model date minus observed date, in days; null when no comparable milestone date exists. */
  deltaDays: number | null;
}

export interface PhenologyStatus {
  status?: string;
  parcelId?: string;
  asOf?: string;
  currentStage?: string;
  deviation?: string;
  phenologySource?: string;
  dataFidelity?: string;
  gdd?: { accumulated?: number };
  stages?: PhenologyStageProjection[];
  // Additive cereal-calendar fields; absent for crops without the calendar.
  model?: PhenologyModel | null;
  calibration?: PhenologyCalibration | null;
  validation?: PhenologyValidation | null;
  sources?: PhenologySource[];
  experimental?: boolean;
  basis?: string;
  notes?: string[];
  milestones?: Partial<Record<PhenologyMilestoneKey, PhenologyMilestone>>;
  observations?: PhenologyObservation[];
}
