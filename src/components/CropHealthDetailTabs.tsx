import React, { useState } from 'react';
import { API_ORIGIN } from '../api/apiOrigin';
import { useTranslation } from '@nekazari/sdk';
import { Sparkline } from './shared/Sparkline';
import { SeverityBadge, SEVERITY_STYLES } from './shared/SeverityBadge';
import { Badge, MetricSection, ProgressBar } from './detail/MetricPrimitives';
import YieldForecastSection from './YieldForecastSection';
import WaterLossSection from './WaterLossSection';
import ZoneHealthPanel from './ZoneHealthPanel';
import CropHealthRisksPanel from './CropHealthRisksPanel';
import { formatRelativeTime } from '../utils/relativeTime';
import { levelIntent, levelKey, normalizeLevel } from '../utils/waterStress';
import type { TFunction } from 'i18next';
import type {
  AssessmentData,
  CorrelationPoint,
  CorrelationStats,
  DiseaseRisk,
  PhenologyParams,
  WaterStressBaseline,
  TrendPoint,
  ZoneAssessmentData,
  ZonesResponse,
} from '../types/assessment';

/** CWSI baseline in °C, or a dash when absent: never a bare unit. */
export const formatBaselineC = (v: number | null | undefined): string =>
  typeof v === 'number' && Number.isFinite(v) ? `${v.toFixed(1)}°C` : '—';

type DetailTab = 'water' | 'plant' | 'risks';

interface CropHealthDetailTabsProps {
  parcelId: string;
  assessment: AssessmentData | null;
  phenology: PhenologyParams | null;
  initialTab?: DetailTab;
  trend: TrendPoint[];
  correlation: CorrelationPoint[];
  correlationStats: CorrelationStats | null;
  diseases?: DiseaseRisk[];
  zones?: ZoneAssessmentData[];
  isWholeParcel?: boolean;
  parcelValues?: ZonesResponse['parcelValues'];
}

const actionLabels: Record<string, string> = {
  NO_ACTION: 'contextPanel.noAction',
  MONITOR: 'contextPanel.monitorEvolution',
  IRRIGATE_SCHEDULED: 'contextPanel.scheduleIrrigation',
  IRRIGATE_IMMEDIATE: 'contextPanel.irrigateImmediately',
};

const KNOWN_FIDELITIES: string[] = ['iot_sensor', 'parcel_weather', 'regional_proxy', 'unavailable'];

const TAB_KEYS: DetailTab[] = ['water', 'plant', 'risks'];

// The open-field index is a model value (parcel) unless a probe produced it.
function openFieldWaterStressLabelKey(fidelity: string, hasUnderPanel: boolean): string {
  if (KNOWN_FIDELITIES.includes(fidelity) && fidelity !== 'iot_sensor' && fidelity !== 'unavailable') {
    return 'detail.waterStressParcel';
  }
  return hasUnderPanel ? 'detail.waterStressOpenField' : 'detail.waterStress';
}

/** "index · fidelity · age", or the unavailable label when there is no usable value. */
function waterStressValue(
  index: number | null | undefined,
  fidelity: string,
  observedAt: string | null | undefined,
  t: TFunction,
): string {
  if (index == null || !KNOWN_FIDELITIES.includes(fidelity) || fidelity === 'unavailable') {
    return t('detail.fidelity.unavailable');
  }
  return `${index.toFixed(2)} · ${t(`detail.fidelity.${fidelity}`)} · ${formatRelativeTime(observedAt, t)}`;
}

const num2 = (v: number | null | undefined): string => (typeof v === 'number' && Number.isFinite(v) ? v.toFixed(2) : '—');

function upperText(b: WaterStressBaseline): string {
  const u = b.upper;
  if (u.valueC != null) return `${num2(u.valueC)} °C`;
  if (u.a0C != null && u.a1CPerKpa != null) return `${num2(u.a0C)} + ${num2(u.a1CPerKpa)}·VPD`;
  return '—';
}

/**
 * Hints under the recommendation. A high level names the method that decided it (CWSI
 * or the balance's Ks); a stage that needs no water gets no deficit hint.
 */
export function recommendationHints(assessment: AssessmentData, t: TFunction): string {
  const level = normalizeLevel(assessment.waterStressLevel);
  const out: string[] = [];
  if (level === 'high') out.push(t(assessment.waterStressMethod === 'cwsi_sensor' ? 'detail.hints.cwsiHigh' : 'detail.hints.ksHigh'));
  if (assessment.mdsSeverity === 'CRITICAL') out.push(t('detail.hints.mdsCritical'));
  if (level !== 'not_needed' && assessment.waterBalanceDeficit != null && assessment.waterBalanceDeficit < -5) {
    out.push(t('detail.hints.deficit'));
  }
  return out.map((h) => `${h} `).join('');
}

/** Technician detail of the water-stress level: method, value, VPD, baselines served and their sources. */
const WaterStressTechnician: React.FC<{
  assessment: AssessmentData;
  phenology: PhenologyParams | null;
  t: TFunction;
}> = ({ assessment, phenology, t }) => {
  const method = assessment.waterStressMethod;
  const value =
    method === 'cwsi_sensor'
      ? assessment.cwsiValue
      : method === 'balance' && assessment.waterStressIndex != null
        ? 1 - assessment.waterStressIndex
        : null;
  const valueLabel = method === 'balance' ? 'Ks' : 'CWSI';
  // Only the baseline the assessment used, and only the citations of the sources it named:
  // an unknown id or an empty list shows nothing rather than everything the species has.
  const usedId = assessment.cwsiBaselineId;
  const baselines = usedId
    ? (phenology?.water_stress_reference?.baselines ?? []).filter((b) => b.id === usedId)
    : [];
  // Orion compacts a one-element array to its value: read it back as a list.
  const rawSources: unknown = assessment.waterStressReferenceSources;
  const wanted: string[] = Array.isArray(rawSources)
    ? rawSources
    : typeof rawSources === 'string' && rawSources ? [rawSources] : [];
  // The balance method is FAO-56's Ks: cite it whenever the balance decided the level.
  const cited = (id: string) => wanted.includes(id) || (method === 'balance' && id === 'fao56');
  const citations = (phenology?.water_stress_reference?.citations ?? []).filter((c) => cited(c.sourceId));
  // Zones have no Ks of their own: their balance level is the parcel's.
  const zoneOfParcelBalance = method === 'balance' && Boolean((assessment as { zoneId?: string | null }).zoneId);
  const techIntent = levelIntent(assessment.waterStressLevel, assessment.irrigationRegime, assessment.overallSeverity);
  return (
    <MetricSection>
      <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
        {t('waterStress.technician.title')}
      </span>
      <div className="flex items-center gap-2 mb-1">
        <Badge intent={techIntent === 'neutral' ? 'default' : techIntent}>
          {t(levelKey(assessment.waterStressLevel, assessment.irrigationRegime))}
        </Badge>
        <span className="text-xs text-nkz-text-muted">{t(`waterStress.method.${method ?? 'none'}`)}</span>
      </div>
      {zoneOfParcelBalance && (
        <p className="text-xs text-nkz-text-muted mb-1">{t('waterStress.technician.parcelBalance')}</p>
      )}
      <div className="grid grid-cols-2 gap-1 text-xs">
        <div><span className="text-nkz-text-muted">{valueLabel}</span><br /><strong className="text-nkz-text-primary">{num2(value)}</strong></div>
        {assessment.vpdKpa != null && (
          <div><span className="text-nkz-text-muted">VPD</span><br /><strong className="text-nkz-text-primary">{num2(assessment.vpdKpa)} kPa</strong></div>
        )}
      </div>
      {assessment.waterStressPhaseBasis && (
        <p className="text-xs text-nkz-text-muted mt-1">{t(`waterStress.phaseBasis.${assessment.waterStressPhaseBasis}`)}</p>
      )}
      {baselines.length > 0 && (
        <div className="mt-2">
          <span className="text-xs text-nkz-text-muted block">{t('waterStress.technician.baseline')}</span>
          {baselines.map((b) => (
            <div key={b.id} className="mt-0.5">
              <div className="grid grid-cols-3 gap-1 text-center text-xs">
              <div><span className="text-nkz-text-muted">a0</span><br /><strong className="text-nkz-text-primary">{num2(b.a0C)} °C</strong></div>
              <div><span className="text-nkz-text-muted">a1</span><br /><strong className="text-nkz-text-primary">{num2(b.a1CPerKpa)} °C/kPa</strong></div>
              <div><span className="text-nkz-text-muted">{t('waterStress.technician.upper')}</span><br /><strong className="text-nkz-text-primary">{upperText(b)}</strong></div>
              </div>
              {b.assumption && <p className="text-xs text-nkz-text-muted">{b.assumption}</p>}
            </div>
          ))}
        </div>
      )}
      {citations.length > 0 && (
        <div className="mt-2">
          <span className="text-xs text-nkz-text-muted block">{t('waterStress.technician.sources')}</span>
          {citations.map((c) => (
            <p key={c.sourceId} className="text-xs text-nkz-text-muted">
              📚 {c.url ? <a className="text-nkz-accent-strong underline" href={c.url} target="_blank" rel="noopener noreferrer">{c.text}</a> : c.text}
            </p>
          ))}
        </div>
      )}
    </MetricSection>
  );
};

const CropHealthDetailTabs: React.FC<CropHealthDetailTabsProps> = ({
  parcelId,
  assessment,
  phenology,
  trend,
  correlation,
  correlationStats,
  diseases = [],
  zones = [],
  isWholeParcel = true,
  parcelValues = {},
  initialTab = 'water',
}) => {
  const { t, i18n } = useTranslation('crop-health');
  const [activeTab, setActiveTab] = useState<DetailTab>(initialTab);

  if (!assessment) {
    // A parcel without an assessment (e.g. just drawn or imported from the cadastre)
    // can still have an in-season forecast, or a reason why not.
    return (
      <>
        <div className="bg-nkz-surface-raised border border-nkz-border rounded-lg p-4 text-center">
          <span className="text-2xl">🌱</span>
          <p className="text-sm text-nkz-text-muted mt-1">{t('contextPanel.noData')}</p>
          <p className="text-xs text-nkz-text-muted mt-1">{t('contextPanel.noDataHint')}</p>
        </div>
        {diseases.length > 0 && <CropHealthRisksPanel diseases={diseases} assessment={null} />}
        <YieldForecastSection parcelId={parcelId} />
        <WaterLossSection parcelId={parcelId} />
      </>
    );
  }

  const sevStyle = SEVERITY_STYLES[assessment.overallSeverity as 'LOW' | 'MEDIUM' | 'HIGH' | 'CRITICAL'] || SEVERITY_STYLES.LOW;
  const cwsiIntent = levelIntent(assessment.waterStressLevel, assessment.irrigationRegime, assessment.overallSeverity);
  const trendCW = trend.filter(p => p.cwsi != null).map(p => p.cwsi!);
  const trendMDS = trend.filter(p => p.mds != null).map(p => p.mds!);
  const trendDir = trendCW.length >= 2 ? (trendCW[trendCW.length - 1] - trendCW[0]) : null;

  return (
    <div className="bg-nkz-surface-raised border border-nkz-border rounded-lg overflow-hidden mb-3">
      <div className="flex border-b border-nkz-border bg-nkz-surface">
        {TAB_KEYS.map((tab) => (
          <button
            key={tab}
            type="button"
            onClick={() => setActiveTab(tab)}
            className={`flex-1 px-2 py-2 text-xs font-medium border-none cursor-pointer ${
              activeTab === tab
                ? 'bg-nkz-accent-soft text-nkz-accent-strong border-b-2 border-b-nkz-accent-base'
                : 'bg-transparent text-nkz-text-muted hover:text-nkz-text-primary'
            }`}
          >
            {t(`tabs.${tab}`)}
          </button>
        ))}
      </div>

      <div className="p-2 space-y-2">
      {activeTab === 'water' && (
        <>
      <ZoneHealthPanel zones={zones} isWholeParcel={isWholeParcel} parcelValues={parcelValues} />
      {/* CWSI Section */}
      {assessment.cwsiValue != null && (
        <MetricSection>
          <div className="flex items-center justify-between mb-1">
            <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider">
              {t('contextPanel.cwsiLabel')}
            </span>
            {trendCW.length >= 2 && <Sparkline data={trendCW} color="var(--nkz-color-danger)" />}
          </div>
          <ProgressBar value={assessment.cwsiValue * 100} intent={cwsiIntent === 'neutral' ? 'default' : cwsiIntent} />
          <p className="text-xs text-nkz-text-primary mt-1">{t(levelKey(assessment.waterStressLevel, assessment.irrigationRegime))}</p>
          {assessment.waterStressPhaseNote === 'rdi' && <p className="text-xs text-nkz-text-muted">{t('waterStress.note.rdi')}</p>}
          {trendDir != null && (
            <p className="text-xs mt-1" style={{ color: Number(trendDir) > 0 ? 'var(--nkz-color-danger)' : 'var(--nkz-color-success)' }}>
              {Number(trendDir) > 0 ? '↑' : '↓'} {Math.abs(Number(trendDir)).toFixed(2)} 7d
              {' — '}
              {Number(trendDir) > 0.05 ? t('contextPanel.declining') : Number(trendDir) < -0.05 ? t('contextPanel.improving') : t('contextPanel.stable')}
            </p>
          )}
        </MetricSection>
      )}

      <WaterStressTechnician assessment={assessment} phenology={phenology} t={t as TFunction} />

      {/* MDS Section */}
      {assessment.mdsValue != null && (
        <MetricSection>
          <div className="flex items-center justify-between mb-1">
            <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider">
              {t('contextPanel.mdsLabel')}
            </span>
            {trendMDS.length >= 2 && <Sparkline data={trendMDS} color="var(--nkz-color-info)" />}
          </div>
          <div className="flex items-center gap-2">
            <span className="text-sm font-mono text-nkz-text-primary">{assessment.mdsValue.toFixed(0)}µm</span>
            {assessment.mdsSeverity && <SeverityBadge severity={assessment.mdsSeverity} />}
          </div>
        </MetricSection>
      )}

      {/* Water Balance Section */}
      {assessment.waterBalanceDeficit != null && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('contextPanel.waterBalanceLabel')}
          </span>
          {assessment.irrigationRegime === 'rainfed' ? (
            // Rainfed: the level is the signal; the millimetres are not shown.
            <Badge intent={cwsiIntent === 'neutral' ? 'default' : cwsiIntent}>
              {t(levelKey(assessment.waterStressLevel, assessment.irrigationRegime))}
            </Badge>
          ) : (
            <span className="font-mono text-sm" style={{ color: assessment.waterBalanceDeficit < 0 ? 'var(--nkz-color-danger)' : 'var(--nkz-color-success)' }}>
              {assessment.waterBalanceDeficit > 0 ? '+' : ''}{assessment.waterBalanceDeficit.toFixed(1)}mm
            </span>
          )}
        </MetricSection>
      )}

      {assessment.soilWaterReason && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('detail.soilReservoir')}
          </span>
          <p className="text-xs text-nkz-text-muted">{t(`detail.noBalance.${assessment.soilWaterReason}`)}</p>
        </MetricSection>
      )}

      {/* Soil Properties */}
      {assessment.soilProperties?.hasData && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            🌱 {t('detail.soilProperties')}
          </span>
          <div className="grid grid-cols-3 gap-1 text-xs">
            <div className="text-nkz-text-muted">FC: <span className="text-nkz-text-primary font-medium">{assessment.soilProperties.fieldCapacity.toFixed(2)}</span></div>
            <div className="text-nkz-text-muted">WP: <span className="text-nkz-text-primary font-medium">{assessment.soilProperties.wiltingPoint.toFixed(2)}</span></div>
            <div className="text-nkz-text-muted">Ksat: <span className="text-nkz-text-primary font-medium">{assessment.soilProperties.ksatMmH.toFixed(0)} mm/h</span></div>
          </div>
          <p className="text-xs text-nkz-text-muted mt-1">
            {assessment.soilProperties.usdaTextureClass} · SCS {assessment.soilProperties.scsHydrologicGroup} · {assessment.soilProperties.source}
            {assessment.soilProperties.sandPct != null && ` · Sand ${assessment.soilProperties.sandPct.toFixed(0)}%`}
            {assessment.soilProperties.clayPct != null && ` · Clay ${assessment.soilProperties.clayPct.toFixed(0)}%`}
          </p>
          {(assessment.soilWaterBalance || assessment.soilWaterRatio != null) && (
            <div className="mt-2">
              <div className="flex items-center justify-between mb-0.5">
                <span className="text-xs text-nkz-text-muted">{t('detail.soilReservoir')}</span>
                <span className="text-xs text-nkz-text-muted">
                  {(assessment.soilWaterBalance?.swMm ?? assessment.soilWaterMm)?.toFixed(0)}/
                  {(assessment.soilWaterBalance?.awcMm ?? assessment.soilAWCmm)?.toFixed(0)} mm
                </span>
              </div>
              <ProgressBar
                value={((assessment.soilWaterBalance?.swRatio ?? assessment.soilWaterRatio) || 0) * 100}
                intent={((assessment.soilWaterBalance?.swRatio ?? assessment.soilWaterRatio) || 0) > 0.5 ? 'positive' : ((assessment.soilWaterBalance?.swRatio ?? assessment.soilWaterRatio) || 0) > 0.3 ? 'warning' : 'negative'}
              />
              {assessment.soilWaterBalance?.stressCoefficientKs != null && (
                <p className="text-xs text-nkz-text-muted mt-1">
                  Ks {assessment.soilWaterBalance.stressCoefficientKs.toFixed(2)}
                  {assessment.soilWaterBalance.actualETmm != null && ` · ETa ${assessment.soilWaterBalance.actualETmm.toFixed(1)} mm`}
                  {assessment.soilWaterBalance.deepPercolationMm != null && assessment.soilWaterBalance.deepPercolationMm > 0 && ` · DP ${assessment.soilWaterBalance.deepPercolationMm.toFixed(1)} mm`}
                </p>
              )}
            </div>
          )}
          {(assessment.waterloggingRisk?.riskLevel ?? assessment.waterloggingRiskLevel) &&
            (assessment.waterloggingRisk?.riskLevel ?? assessment.waterloggingRiskLevel) !== 'LOW' && (
            <p className="text-xs mt-1" style={{ color: 'var(--nkz-color-info)' }}>
              💦 {assessment.waterloggingRisk?.riskLevel ?? assessment.waterloggingRiskLevel}
              {' '}({(assessment.waterloggingRisk?.saturationHours ?? assessment.waterloggingSaturationHours)?.toFixed(0)}h)
              {assessment.waterloggingRisk?.excessMm != null && ` · +${assessment.waterloggingRisk.excessMm.toFixed(0)} mm`}
              {assessment.waterloggingRisk?.drainageRateMmH != null && ` · drain ${assessment.waterloggingRisk.drainageRateMmH.toFixed(1)} mm/h`}
            </p>
          )}
        </MetricSection>
      )}

      {/* Water stress index (open field) — independent of Soil data */}
      {assessment.waterStressFidelity && (
        <MetricSection>
          <p className="text-xs text-nkz-text-muted">
            {t(openFieldWaterStressLabelKey(assessment.waterStressFidelity, Boolean(assessment.underPanelWaterStressFidelity)))}{' '}
            {waterStressValue(assessment.waterStressIndex, assessment.waterStressFidelity, assessment.waterStressObservedAt, t)}
          </p>
        </MetricSection>
      )}
      {assessment.underPanelWaterStressFidelity && (
        <MetricSection>
          <p className="text-xs text-nkz-text-muted">
            {t('detail.waterStressUnderPanel')}{' '}
            {waterStressValue(assessment.underPanelWaterStressIndex, assessment.underPanelWaterStressFidelity, assessment.underPanelWaterStressObservedAt, t)}
          </p>
        </MetricSection>
      )}
      <WaterLossSection parcelId={parcelId} />
        </>
      )}

      {activeTab === 'plant' && (
        <>
      {/* Soil suitability — committed crop × real parcel soil (bioorch verdict) */}
      {assessment.soilSuitability && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('soilSuitability.title')}
          </span>
          <div className="flex items-center gap-2 text-sm">
            <Badge intent={
              assessment.soilSuitability.verdict === 'suitable' ? 'positive'
                : assessment.soilSuitability.verdict === 'marginal' ? 'warning'
                  : assessment.soilSuitability.verdict === 'unsuitable' ? 'negative'
                    : 'default'
            }>
              {t(`soilSuitability.verdict.${assessment.soilSuitability.verdict}`)}
            </Badge>
            {assessment.soilSuitability.confidence && (
              <span className="text-nkz-text-muted">
                {t(`soilSuitability.confidence.${assessment.soilSuitability.confidence}`)}
              </span>
            )}
          </div>
          {assessment.soilSuitability.verdict === 'unknown' ? (
            <p className="text-xs text-nkz-text-muted mt-1">{t('soilSuitability.noData')}</p>
          ) : (
            assessment.soilSuitability.reason && (
              <p className="text-xs text-nkz-text-primary mt-1">{assessment.soilSuitability.reason}</p>
            )
          )}
        </MetricSection>
      )}

      {/* Phenology progress */}
      {(assessment.stageProgressPct != null || assessment.phenologyDeviation || assessment.gddAccumulated != null) && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('contextPanel.phenologyProgressLabel')}
          </span>
          {assessment.stageProgressPct != null && (
            <ProgressBar value={assessment.stageProgressPct} intent={assessment.stageProgressPct > 80 ? 'warning' : 'positive'} />
          )}
          <p className="text-xs text-nkz-text-muted mt-1">
            {assessment.phenologyDeviation && `${t('detail.phenologyDeviation')}: ${assessment.phenologyDeviation} · `}
            {assessment.gddAccumulated != null && `GDD ${assessment.gddAccumulated.toFixed(0)}`}
          </p>
        </MetricSection>
      )}

      {/* Thermal detail */}
      {assessment.thermalCondition && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('thermal')}
          </span>
          <div className="flex items-center gap-2 text-sm">
            {assessment.thermalSeverity && <SeverityBadge severity={assessment.thermalSeverity} />}
            <span className="text-nkz-text-primary">{assessment.thermalCondition}</span>
          </div>
          {assessment.thermalDataFidelity && (
            <p className="text-xs text-nkz-text-muted mt-1">{assessment.thermalDataFidelity}</p>
          )}
        </MetricSection>
      )}

      {/* Vigor detail */}
      {assessment.vigorIndex != null && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('vigor')}
          </span>
          <div className="flex items-center gap-2">
            <span className="text-sm font-mono text-nkz-text-primary">{assessment.vigorIndex.toFixed(2)}</span>
            {assessment.vigorCondition && <Badge>{assessment.vigorCondition}</Badge>}
          </div>
          <p className="text-xs text-nkz-text-muted mt-1">
            {assessment.vigorIndexUsed && `${assessment.vigorIndexUsed}`}
            {assessment.growthAnomaly != null && ` · anomaly ${assessment.growthAnomaly.toFixed(2)}`}
            {assessment.vigorDataFidelity && ` · ${assessment.vigorDataFidelity}`}
          </p>
        </MetricSection>
      )}

      {/* VHI / ASIS */}
      {assessment.vhi?.vhi != null && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('detail.vhiLabel')}
          </span>
          <div className="grid grid-cols-4 gap-1 text-xs text-center">
            <div><span className="text-nkz-text-muted">VHI</span><br /><strong>{assessment.vhi.vhi?.toFixed(0)}</strong></div>
            <div><span className="text-nkz-text-muted">VCI</span><br /><strong>{assessment.vhi.vci?.toFixed(0) ?? '—'}</strong></div>
            <div><span className="text-nkz-text-muted">TCI</span><br /><strong>{assessment.vhi.tci?.toFixed(0) ?? '—'}</strong></div>
            <div><span className="text-nkz-text-muted">ASIS</span><br /><strong>{assessment.vhi.asiPct?.toFixed(0) ?? '—'}%</strong></div>
          </div>
        </MetricSection>
      )}

      {/* SAR */}
      {assessment.sar && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('detail.sarLabel')}
          </span>
          <p className="text-xs text-nkz-text-primary">
            {assessment.sar.isFlooded ? t('detail.sarFlooded') : t('detail.sarNoFlood')}
            {assessment.sar.surfaceMoistureIndex != null && ` · SMI ${assessment.sar.surfaceMoistureIndex.toFixed(2)}`}
            {assessment.sar.waterloggingRisk && ` · ${assessment.sar.waterloggingRisk}`}
          </p>
        </MetricSection>
      )}

      {/* Soil sensors */}
      {assessment.soilSensors && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('detail.soilSensors')}
          </span>
          <div className="grid grid-cols-2 gap-1 text-xs">
            {assessment.soilSensors.ph != null && <div>pH <strong>{assessment.soilSensors.ph.toFixed(1)}</strong></div>}
            {assessment.soilSensors.ec != null && <div>EC <strong>{assessment.soilSensors.ec.toFixed(2)}</strong></div>}
            {assessment.soilSensors.moisturePct != null && <div>θ <strong>{assessment.soilSensors.moisturePct.toFixed(1)}%</strong></div>}
            {assessment.soilSensors.temperatureC != null && <div>T <strong>{assessment.soilSensors.temperatureC.toFixed(1)}°C</strong></div>}
          </div>
        </MetricSection>
      )}

      {/* Phenology Params */}
      {phenology && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('contextPanel.phenologyParamsLabel')}
          </span>
          <div className="grid grid-cols-2 gap-1 text-center text-xs">
            <div><span className="text-nkz-text-muted">Kc</span><br /><strong className="text-nkz-text-primary">{assessment.kc?.toFixed(2) ?? '—'}</strong></div>
            <div><span className="text-nkz-text-muted">MDS ref</span><br /><strong className="text-nkz-text-primary">{phenology.mds_ref?.toFixed(0)}µm</strong></div>
          </div>
          {phenology.provenance && (
            <p className="text-xs text-nkz-text-muted mt-1">
              📚 {phenology.provenance.short}{phenology.provenance.author && ` — ${phenology.provenance.author}`}{phenology.provenance.year && ` (${phenology.provenance.year})`}
            </p>
          )}
          {phenology.match_level && (
            <p className="text-xs text-nkz-text-muted">{t('contextPanel.matchLevel', { level: phenology.match_level.toUpperCase() })}</p>
          )}
        </MetricSection>
      )}
      <YieldForecastSection parcelId={parcelId} />
      {/* Composite Stress */}
      {assessment.compositeStressIndex != null && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('contextPanel.compositeStressLabel')}
          </span>
          <ProgressBar value={Math.min(assessment.compositeStressIndex, 100)} intent={assessment.compositeStressIndex > 75 ? 'negative' : assessment.compositeStressIndex > 50 ? 'warning' : 'positive'} />
          {assessment.dominantStressor && assessment.dominantStressor !== 'none' && (
            <p className="text-xs text-nkz-text-muted mt-1">{t('contextPanel.dominantStressor', { stressor: assessment.dominantStressor })}</p>
          )}
          {assessment.compositeStress && (
            <div className="grid grid-cols-3 gap-1 text-xs mt-2">
              {assessment.compositeStress.waterContribution != null && (
                <div className="text-nkz-text-muted">💧 {assessment.compositeStress.waterContribution.toFixed(0)}</div>
              )}
              {assessment.compositeStress.thermalContribution != null && (
                <div className="text-nkz-text-muted">🔥 {assessment.compositeStress.thermalContribution.toFixed(0)}</div>
              )}
              {assessment.compositeStress.vigorContribution != null && (
                <div className="text-nkz-text-muted">🌿 {assessment.compositeStress.vigorContribution.toFixed(0)}</div>
              )}
            </div>
          )}
          {assessment.compositeStress?.stageKy != null && (
            <p className="text-xs text-nkz-text-muted mt-1">Ky {assessment.compositeStress.stageKy.toFixed(2)}</p>
          )}
        </MetricSection>
      )}

      {/* WUE */}
      {assessment.wueStatus != null && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('contextPanel.wueLabel')}
          </span>
          {assessment.wueStatus === 'suppressed' ? (
            <p className="text-xs text-nkz-text-muted">⚠️ {t('contextPanel.wueSuppressed')}</p>
          ) : (
            assessment.wueKgM3 != null && (
              <div>
                <div className="flex items-center gap-2">
                  <span className="text-sm font-mono text-nkz-text-primary">{assessment.wueKgM3.toFixed(2)} kg/m³</span>
                  <Badge intent={assessment.wueTrend === 'improving' ? 'positive' : assessment.wueTrend === 'declining' ? 'negative' : 'default'}>
                    {assessment.wueTrend === 'improving' ? '↑' : assessment.wueTrend === 'declining' ? '↓' : '→'}
                  </Badge>
                </div>
                {(assessment.wueBiomassKg != null || assessment.wueWaterAppliedMm != null) && (
                  <p className="text-xs text-nkz-text-muted mt-1">
                    {assessment.wueBiomassKg != null && `${assessment.wueBiomassKg.toFixed(0)} kg biomass`}
                    {assessment.wueWaterAppliedMm != null && ` · ${assessment.wueWaterAppliedMm.toFixed(0)} mm applied`}
                  </p>
                )}
              </div>
            )
          )}
        </MetricSection>
      )}

      {/* Yield Gap */}
      {assessment.yieldUtilizationPct != null && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('contextPanel.yieldGapLabel')}
          </span>
          <ProgressBar value={Math.min(assessment.yieldUtilizationPct, 100)} intent={assessment.yieldUtilizationPct > 80 ? 'positive' : assessment.yieldUtilizationPct > 60 ? 'warning' : 'negative'} />
          {assessment.yieldGapConfidence && (
            <p className="text-xs text-nkz-text-muted mt-1">
              {t('contextPanel.yieldGapConfidence', { confidence: assessment.yieldGapConfidence })}
            </p>
          )}
          <p className="text-xs text-nkz-text-muted mt-1">{t('contextPanel.yieldGapInstantNote')}</p>
        </MetricSection>
      )}

      {/* Data Fidelity */}
      {assessment.dataFidelity && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('contextPanel.dataFidelityLabel')}
          </span>
          <Badge intent={assessment.dataFidelity === 'onsite_calibrated' ? 'positive' : assessment.dataFidelity === 'onsite_uncalibrated' ? 'warning' : 'info'}>
            {assessment.dataFidelity}
          </Badge>
        </MetricSection>
      )}

      {/* Recommendation */}
      <div className="bg-nkz-surface border border-nkz-border rounded-lg p-3" style={{ borderLeft: `4px solid ${sevStyle.border}` }}>
        <div className="flex items-start gap-2">
          <SeverityBadge severity={assessment.overallSeverity} dotOnly />
          <div>
            <strong className="text-sm text-nkz-text-primary">
              {t(actionLabels[assessment.recommendedAction] || assessment.recommendedAction)}
            </strong>
            <p className="text-xs text-nkz-text-muted mt-0.5">
              {recommendationHints(assessment, t as TFunction)}
              {t('contextPanel.basedOn', {
                source: assessment.phenologySource === 'bioorchestrator' ? t('contextPanel.specificParams') : t('contextPanel.genericParams'),
              })}.
            </p>
          </div>
        </div>
      </div>
      <details className="border border-nkz-border rounded-lg p-2">
        <summary className="text-xs text-nkz-text-secondary font-medium cursor-pointer">{t('contextPanel.correlationLabel')}</summary>
        <div className="space-y-2 mt-2">
      {/* Correlation */}
      {correlation.length >= 3 && (
        <MetricSection>
          <span className="text-xs text-nkz-text-secondary font-medium uppercase tracking-wider block mb-1">
            {t('contextPanel.correlationLabel')}
          </span>
          <div className="space-y-0.5">
            {correlation.slice(-5).map((p, i) => (
              <div key={i} className="flex items-center gap-2 text-xs">
                <span className="text-nkz-text-muted w-20">{p.date?.slice(0, 10)}</span>
                <span style={{ color: (p.ndvi || 0) > 0.5 ? 'var(--nkz-color-success)' : 'var(--nkz-color-warning)' }}>NDVI {(p.ndvi || 0).toFixed(2)}</span>
                <span className="text-nkz-text-secondary">CWSI {(p.cwsi || 0).toFixed(2)}</span>
              </div>
            ))}
          </div>
          {correlationStats?.r2 != null && correlationStats.n >= 3 && (
            <p className="text-xs text-nkz-text-muted mt-1">
              {t('detail.correlationStats', { r2: correlationStats.r2.toFixed(3), n: correlationStats.n })}
            </p>
          )}
        </MetricSection>
      )}

      <p className="text-xs text-nkz-text-muted">
        {t('contextPanel.updated')} {assessment.assessedAt ? new Date(assessment.assessedAt).toLocaleString(i18n?.language || 'es') : '—'}
        {' · '}
        <a href={`${API_ORIGIN}/api/crop-health/assessments/export?parcelId=${parcelId}&days=30`} className="text-nkz-accent-base underline" download>
          📥 {t('contextPanel.exportCsv')}
        </a>
      </p>
        </div>
      </details>
        </>
      )}

      {activeTab === 'risks' && (
        <CropHealthRisksPanel diseases={diseases} assessment={assessment} />
      )}
      </div>
    </div>
  );
};

export default CropHealthDetailTabs;
