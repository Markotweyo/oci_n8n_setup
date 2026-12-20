import { useState, useMemo, useEffect, useCallback } from 'react';
import { tariffApi } from './api/tariffApi.js';
import {
  Search, Calculator, ShieldCheck, FileText, Globe, Layers,
  CheckCircle2, AlertTriangle, Copy, Download, Printer,
  ArrowRight, ChevronDown, BarChart3,
  Upload, Trash2, Plus, RefreshCw, Menu, X,
  FileSpreadsheet, Ship, Plane, History, Sparkles,
} from 'lucide-react';

// =============================================================================
// 1. CENTRALIZED API CONFIGURATION & ADAPTER LAYER
// =============================================================================
const API_CONFIG = {
  BASE_URL: tariffApi.baseUrl,
  MODE: 'live',
  VERSION: 'v1',
};

const COUNTRIES = [
  { code: 'CN', name: 'China' },
  { code: 'MX', name: 'Mexico' },
  { code: 'VN', name: 'Vietnam' },
  { code: 'DE', name: 'Germany' },
  { code: 'KR', name: 'South Korea' },
  { code: 'IN', name: 'India' },
  { code: 'CA', name: 'Canada' },
  { code: 'JP', name: 'Japan' },
  { code: 'KE', name: 'Kenya' },
  { code: 'GB', name: 'United Kingdom' },
];

const DESTINATIONS = [
  { code: 'US', name: 'United States (US)', currency: 'USD', symbol: '$' },
  { code: 'UK', name: 'United Kingdom (UK)', currency: 'GBP', symbol: '£' },
  { code: 'EU', name: 'European Union (EU)', currency: 'EUR', symbol: '€' },
];

// =============================================================================
// 2. CSV / JSON EXPORT UTILITIES (WITH FORMULA INJECTION PROTECTION)
// =============================================================================
function escapeCsvCell(val) {
  const str = val === null || val === undefined ? '' : String(val);
  const safe = /^[=+\-@\t\r]/.test(str) ? `'${str}` : str;
  return `"${safe.replace(/"/g, '""')}"`;
}

function downloadCsv(filename, headers, rows) {
  const csvContent = [
    headers.map(escapeCsvCell).join(','),
    ...rows.map((r) => r.map(escapeCsvCell).join(',')),
  ].join('\n');
  const blob = new Blob([csvContent], { type: 'text/csv;charset=utf-8;' });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  URL.revokeObjectURL(url);
}

function downloadJson(filename, data) {
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  URL.revokeObjectURL(url);
}

function mapClassificationResult(classification, form) {
  const status = classification.status === 'COMPLETED'
    ? 'Resolved'
    : classification.status === 'NEEDS_CLARIFICATION' ? 'Needs Answer' : classification.status;
  const citations = classification.cited_rulings || [];
  return {
    code: classification.final_hts_code_formatted || classification.final_hts_code || 'Unresolved',
    status,
    confidence: classification.confidence_score ?? 0,
    carrierDesc: form.description || form.title,
    rawTitle: form.title || classification.extracted_facts?.item_name || 'Product',
    ruling: citations.length
      ? citations.map((ruling) => ruling.ruling_number).join(', ')
      : 'No matching ruling records loaded.',
    origin: form.origin || 'US',
    destination: form.destination || 'US',
    currency: 'USD',
    symbol: '$',
    value: Number(form.value) || 0,
    shippingMode: form.shippingMode || 'air',
    clarifyingQuestion: classification.clarification_questions?.[0]?.question || null,
    rounds: (classification.applied_gri_path || []).map((step, index) => ({
      round: index + 1,
      title: `${step.gri_rule}: ${step.outcome}`,
      gri: step.gri_rule,
      candidates: [{ code: step.outcome, decision: 'Applied', reason: step.reasoning }],
    })),
    dutyStack: [],
    dutyAvailable: false,
    dutyGap: status === 'Resolved' ? 'Duty estimate has not been loaded.' : 'Duty estimate is unavailable until classification is resolved.',
    totalDutiesAndFees: null,
    totalDutyPct: null,
    totalLandedCost: null,
    deMinimis: null,
    warnings: classification.warnings || [],
    timestamp: new Date().toISOString().slice(0, 10),
    classification,
  };
}

function mapDutyEstimate(classification, dutyResponse, origin) {
  const duty = dutyResponse.results.find((item) => item.origin_country === origin);
  if (!duty) throw new Error(`The backend returned no duty estimate for ${origin}.`);
  const colors = {
    MFN: '#2B2520',
    PREFERENTIAL: '#0D9488',
    COLUMN_2: '#7C2D12',
    SECTION_301: '#E85D2A',
    SECTION_232: '#D97706',
    MPF: '#6366F1',
  };
  return {
    ...classification,
    dutyStack: duty.components.map((component, index) => ({
      id: `${component.component_type}-${index}`,
      label: component.label,
      pct: component.rate_pct,
      amount: component.amount_usd,
      applied: component.amount_usd > 0,
      color: colors[component.component_type] || '#64748B',
      note: [component.basis, component.notes].filter(Boolean).join(' — '),
      basis: component.basis,
    })),
    dutyAvailable: true,
    dutyGap: null,
    totalDutiesAndFees: duty.payable_duty_usd + duty.merchandise_processing_fee_usd,
    totalDutyPct: duty.effective_duty_rate_pct,
    totalLandedCost: duty.landed_cost_usd,
    deMinimis: duty.de_minimis.eligible
      ? `Eligible — ${duty.de_minimis.reasons.join(' ')}`
      : `Not eligible — ${duty.de_minimis.reasons.join(' ')}`,
    warnings: [...classification.warnings, ...duty.warnings],
    dutyResponse,
  };
}

function classificationRequest(form, clarificationAnswers = {}) {
  const description = [form.title, form.description, form.material].filter(Boolean).join('\n');
  return {
    sku: form.sku || undefined,
    product: {
      name: form.title || undefined,
      description,
      materials: form.material ? [{ material: form.material }] : [],
      unit_value_usd: Number(form.value) || undefined,
    },
    strict_clarification: true,
    clarification_answers: clarificationAnswers,
  };
}

async function classifyAndEstimate(form, apiKey, clarificationAnswers = {}) {
  const classification = await tariffApi.classify(classificationRequest(form, clarificationAnswers), apiKey);
  let result = mapClassificationResult(classification, form);
  if (classification.status !== 'COMPLETED') return result;
  if (form.destination !== 'US') {
    return { ...result, dutyGap: `No tariff data loaded for ${form.destination}.` };
  }
  const customsValue = Number(form.value);
  if (!Number.isFinite(customsValue) || customsValue <= 0) {
    return { ...result, dutyGap: 'Enter a positive customs value to calculate duties.' };
  }
  try {
    const dutyResponse = await tariffApi.estimateDuty({
      hts_code: classification.final_hts_code,
      candidate_origins: [form.origin],
      destination_country: form.destination,
      customs_value_usd: customsValue,
    });
    result = mapDutyEstimate(result, dutyResponse, form.origin);
  } catch (error) {
    result = { ...result, dutyGap: error.message };
  }
  return result;
}

// =============================================================================
// 4. REUSABLE UI PRIMITIVES (WARM PARCHMENT / DARK SLATE / TERRACOTTA)
// =============================================================================
function StatusBadge({ variant = 'neutral', children, icon: Icon }) {
  const styles = {
    neutral: 'bg-[#F0ECE6] text-[#4A433D] border-[#E5E0D8]',
    emerald: 'bg-[#DCFCE7] text-[#15803D] border-[#BBF7D0]',
    amber: 'bg-[#FEF3C7] text-[#B45309] border-[#FDE68A]',
    terracotta: 'bg-[#FFEDE6] text-[#C2410C] border-[#FCD2C1]',
    dark: 'bg-[#2B2520] text-[#FAF8F5] border-[#3F3731]',
    red: 'bg-red-50 text-red-700 border-red-200',
  };
  return (
    <span className={`inline-flex items-center gap-1.5 px-2.5 py-0.5 rounded-full text-xs font-medium border ${styles[variant]}`}>
      {Icon && <Icon className="w-3.5 h-3.5 shrink-0" />}
      {children}
    </span>
  );
}

function Card({ children, className = '' }) {
  return (
    <div className={`bg-white border border-[#E5E0D8] rounded-xl shadow-[0_1px_2px_rgba(30,27,24,0.04)] ${className}`}>
      {children}
    </div>
  );
}

function Button({ children, variant = 'primary', size = 'md', className = '', ...props }) {
  const base = 'inline-flex items-center justify-center gap-2 font-medium rounded-lg transition-colors focus:outline-none focus:ring-2 focus:ring-[#E85D2A]/30 disabled:opacity-50 disabled:cursor-not-allowed cursor-pointer';
  const sizes = {
    sm: 'text-xs px-3 py-1.5',
    md: 'text-sm px-4 py-2.5',
    lg: 'text-sm px-5 py-3',
  };
  const variants = {
    primary: 'bg-[#E85D2A] hover:bg-[#D14E1F] text-white border border-[#D14E1F]/20 shadow-xs',
    dark: 'bg-[#1E1B18] hover:bg-[#2B2520] text-[#FAF8F5] border border-[#2B2520]',
    secondary: 'bg-white hover:bg-[#FAF8F5] text-[#1E1B18] border border-[#D8D1C7]',
    subtle: 'bg-[#F0ECE6] hover:bg-[#E5E0D8] text-[#1E1B18] border border-transparent',
    danger: 'bg-red-600 hover:bg-red-700 text-white border border-red-700/20',
  };
  return (
    <button className={`${base} ${sizes[size]} ${variants[variant]} ${className}`} {...props}>
      {children}
    </button>
  );
}

function Toast({ message, onClose }) {
  if (!message) return null;
  return (
    <div className="fixed bottom-5 right-5 z-50 bg-[#1E1B18] text-[#FAF8F5] px-4 py-2.5 rounded-lg shadow-xl text-sm flex items-center gap-2.5 border border-[#3A332D]">
      <CheckCircle2 className="w-4 h-4 text-[#16A34A] shrink-0" />
      <span>{message}</span>
      <button onClick={onClose} className="text-[#A89F96] hover:text-white ml-1" aria-label="Close">
        <X className="w-3.5 h-3.5" />
      </button>
    </div>
  );
}

// =============================================================================
// 5. AUDIT-DEFENSIBLE DECISION CARD (4-ROUND GRI + DUTY STACK + CLARIFICATION)
// =============================================================================
function DecisionCard({ result, onOriginSwitch, onClarifySubmit, onCopy, onSaveToLibrary, busy = false }) {
  const [openRound, setOpenRound] = useState(1);
  const [answerText, setAnswerText] = useState('');

  if (!result) return null;

  const isResolved = result.status === 'Resolved';
  const totalBarBase = Math.max(Number(result.totalDutiesAndFees) || 0, 1);

  return (
    <div className="space-y-4">
      {/* Top Dark Slate Decision Header */}
      <div className="bg-[#1E1B18] text-[#FAF8F5] rounded-xl border border-[#2B2520] p-5 shadow-md space-y-4">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <p className="text-[11px] font-semibold uppercase tracking-[0.14em] text-[#A89F96]">
              Classification Decision • {result.destination} Market
            </p>
            <div className="flex flex-wrap items-center gap-3 mt-1.5">
              <span className="font-mono text-3xl sm:text-4xl font-bold tracking-tight text-white">
                {result.code}
              </span>
              <StatusBadge
                variant={isResolved ? 'emerald' : 'amber'}
                icon={isResolved ? CheckCircle2 : AlertTriangle}
              >
                {result.status}
              </StatusBadge>
            </div>
          </div>

          <div className="text-right bg-[#2B2520] px-3.5 py-2 rounded-lg border border-[#3F3731]">
            <p className="text-[10px] uppercase tracking-wider text-[#A89F96]">Confidence Score</p>
            <p className={`font-mono text-xl font-bold ${isResolved ? 'text-[#4ADE80]' : 'text-[#FBBF24]'}`}>
              {(result.confidence * 100).toFixed(0)}%
            </p>
          </div>
        </div>

        {/* Carrier-Ready Legal Customs Description */}
        <div className="bg-[#2B2520] border border-[#3F3731] rounded-lg p-3.5 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
          <div>
            <p className="text-[10px] uppercase tracking-wider text-[#E85D2A] font-semibold mb-0.5">
              Product Description
            </p>
            <p className="text-sm text-[#FAF8F5] leading-snug">{result.carrierDesc}</p>
            <p className="text-[11px] text-[#A89F96] mt-1">Rulings: <span className="font-mono">{result.ruling}</span></p>
          </div>
          <div className="flex gap-2 shrink-0">
            <Button
              size="sm"
              variant="primary"
              onClick={() => onCopy(result.carrierDesc, 'Product description copied')}
            >
              <Copy className="w-3.5 h-3.5" /> Copy
            </Button>
            {onSaveToLibrary && (
              <Button size="sm" variant="subtle" onClick={() => onSaveToLibrary(result)}>
                <Plus className="w-3.5 h-3.5" /> Save SKU
              </Button>
            )}
          </div>
        </div>
      </div>

      {/* Inline Clarifying Question Box (Appears when confidence < 0.80) */}
      {result.clarifyingQuestion && (
        <Card className="p-4 border-[#F59E0B] bg-[#FFFBEB] space-y-3">
          <div className="flex items-start gap-2.5">
            <AlertTriangle className="w-5 h-5 text-[#D97706] shrink-0 mt-0.5" />
            <div>
              <h4 className="text-sm font-bold text-[#92400E]">Needs Answer — Resolve to Verified Status</h4>
              <p className="text-xs text-[#78350F] mt-0.5">{result.clarifyingQuestion}</p>
            </div>
          </div>
          <div className="flex flex-col sm:flex-row gap-2">
            <input
              value={answerText}
              onChange={(e) => setAnswerText(e.target.value)}
              placeholder='e.g., "Empty housing, cells ship separately"'
              className="flex-1 rounded-lg border border-[#FCD34D] bg-white px-3 py-2 text-sm text-[#1E1B18] focus:outline-none focus:ring-2 focus:ring-[#D97706]/30"
            />
            <Button
              variant="primary"
              size="sm"
              onClick={() => {
              onClarifySubmit(answerText);
                setAnswerText('');
              }}
              disabled={!answerText.trim() || busy}
            >
              <RefreshCw className="w-3.5 h-3.5" /> Re-Classify
            </Button>
          </div>
        </Card>
      )}

      {result.dutyAvailable ? (
      <Card className="p-5 space-y-4">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <h3 className="text-sm font-bold text-[#1E1B18] uppercase tracking-wide">Stacked Duty & Landed Cost</h3>
            <p className="text-xs text-[#6B625A]">De Minimis: <span className="font-medium text-[#1E1B18]">{result.deMinimis}</span></p>
          </div>
          <div className="text-right">
            <p className="text-[11px] text-[#6B625A] uppercase">Total Estimated Landed</p>
            <p className="font-mono text-2xl font-bold text-[#1E1B18]">
              {result.symbol}{result.totalLandedCost.toLocaleString('en-US', { minimumFractionDigits: 2 })}
              <span className="text-xs font-normal text-[#E85D2A] ml-1.5">({result.totalDutyPct}% duty)</span>
            </p>
          </div>
        </div>

        {/* Horizontal Segmented Duty Bar */}
        <div className="h-3.5 w-full rounded-full overflow-hidden flex bg-[#F0ECE6] border border-[#E5E0D8]">
          {result.dutyStack.filter((d) => d.applied && d.amount > 0).map((seg) => (
            <div
              key={seg.id}
              title={`${seg.label}: ${result.symbol}${seg.amount.toFixed(2)}`}
              style={{ width: `${(seg.amount / totalBarBase) * 100}%`, backgroundColor: seg.color }}
              className="h-full transition-all duration-300"
            />
          ))}
        </div>

        {/* Itemized Ledger (Applied + Exempt rules) */}
        <div className="divide-y divide-[#F0ECE6] text-xs">
          {result.dutyStack.map((item) => (
            <div key={item.id} className="py-2.5 flex items-start justify-between gap-3">
              <div className="flex items-start gap-2">
                <span className="w-2.5 h-2.5 rounded-full mt-1 shrink-0" style={{ backgroundColor: item.applied ? item.color : '#D8D1C7' }} />
                <div>
                  <div className="flex items-center gap-2">
                    <span className="font-semibold text-[#1E1B18]">{item.label}</span>
                    {item.applied ? (
                      <span className="text-[10px] font-semibold text-[#E85D2A]">Applied</span>
                    ) : (
                      <span className="text-[10px] font-medium text-[#15803D] bg-[#DCFCE7] px-1.5 rounded">Exempt / Not Applied</span>
                    )}
                  </div>
                  <p className="text-[#6B625A] mt-0.5">{item.note}</p>
                </div>
              </div>
              <div className="text-right font-mono shrink-0">
                <div className="font-semibold text-[#1E1B18]">{result.symbol}{item.amount.toFixed(2)}</div>
                <div className="text-[10px] text-[#6B625A]">{item.pct == null ? item.basis : `${item.pct}%`}</div>
              </div>
            </div>
          ))}
        </div>

        {/* Interactive Origin Switcher */}
        {onOriginSwitch && (
          <div className="pt-3 border-t border-[#E5E0D8] flex flex-wrap items-center justify-between gap-2">
            <span className="text-xs font-semibold text-[#4A433D]">What-If Origin Switcher:</span>
            <div className="flex flex-wrap gap-1.5">
              {['CN', 'MX', 'VN', 'DE'].map((iso) => (
                <button
                  key={iso}
                  onClick={() => onOriginSwitch(iso)}
                  disabled={busy}
                  className={`px-3 py-1 rounded-md text-xs font-mono font-semibold border transition-colors cursor-pointer ${
                    result.origin === iso
                      ? 'bg-[#1E1B18] text-white border-[#1E1B18]'
                      : 'bg-[#FAF8F5] text-[#4A433D] border-[#D8D1C7] hover:border-[#E85D2A]'
                  }`}
                >
                  {iso}
                </button>
              ))}
            </div>
          </div>
        )}
      </Card>
      ) : (
        <Card className="p-4 bg-[#FFFBEB] border-[#F59E0B] text-xs text-[#92400E]">
          <div className="flex items-start gap-2">
            <AlertTriangle className="w-4 h-4 shrink-0" />
            <p>{result.dutyGap || 'Duty estimate unavailable.'}</p>
          </div>
        </Card>
      )}

      {result.warnings?.length > 0 && (
        <Card className="p-4 bg-[#FFFBEB] border-[#F59E0B] text-xs text-[#92400E] space-y-1">
          <strong>Backend coverage and calculation notes</strong>
          {result.warnings.map((warning, index) => <p key={`${index}-${warning}`}>{warning}</p>)}
        </Card>
      )}

      {/* Accordion: 4-Round Step-by-Step GRI Reasoning */}
      <Card className="overflow-hidden">
        <div className="px-5 py-3.5 bg-[#FAF8F5] border-b border-[#E5E0D8] flex items-center justify-between">
          <h3 className="text-xs font-bold uppercase tracking-wider text-[#1E1B18]">
            Backend GRI Audit Trail
          </h3>
          <span className="text-[11px] font-mono text-[#6B625A]">Click to inspect</span>
        </div>
        <div className="divide-y divide-[#E5E0D8]">
          {result.rounds.map((r) => {
            const isOpen = openRound === r.round;
            return (
              <div key={r.round}>
                <button
                  onClick={() => setOpenRound(isOpen ? 0 : r.round)}
                  className="w-full px-5 py-3 flex items-center justify-between text-left hover:bg-[#FAF8F5] transition-colors cursor-pointer"
                >
                  <div>
                    <p className="text-sm font-semibold text-[#1E1B18]">{r.title}</p>
                    <p className="text-[11px] text-[#6B625A]">{r.gri}</p>
                  </div>
                  <ChevronDown className={`w-4 h-4 text-[#6B625A] transition-transform ${isOpen ? 'rotate-180' : ''}`} />
                </button>
                {isOpen && (
                  <div className="px-5 pb-4 pt-1 bg-[#FAF8F5]/60">
                    <div className="overflow-x-auto">
                      <table className="w-full text-xs text-left border border-[#E5E0D8] rounded-lg bg-white">
                        <thead className="bg-[#F0ECE6] text-[#4A433D] uppercase text-[10px]">
                          <tr><th className="p-2.5">Candidate Provision</th><th className="p-2.5">Status</th><th className="p-2.5">Selection / Exclusion Reason</th></tr>
                        </thead>
                        <tbody className="divide-y divide-[#E5E0D8]">
                          {r.candidates.map((c, idx) => (
                            <tr key={`${c.code}-${c.decision}-${idx}`}>
                              <td className="p-2.5 font-mono font-bold text-[#1E1B18]">{c.code}</td>
                              <td className="p-2.5">
                                <StatusBadge variant={c.decision === 'Selected' ? 'emerald' : 'neutral'}>{c.decision}</StatusBadge>
                              </td>
                              <td className="p-2.5 text-[#4A433D]">{c.reason}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </Card>
    </div>
  );
}

// =============================================================================
// 6. PRESERVED FREE PUBLIC TOOLS (ALL 10 TOOLS)
// =============================================================================
function DutyCalculatorTool({ onToast }) {
  const [code, setCode] = useState('8518.30.2000');
  const [origin, setOrigin] = useState('CN');
  const [dest, setDest] = useState('US');
  const [value, setValue] = useState('10000');
  const [res, setRes] = useState(null);
  const [loading, setLoading] = useState(false);

  const run = async (selectedOrigin = origin) => {
    setLoading(true);
    try {
      const response = await tariffApi.estimateDuty({
        hts_code: code,
        candidate_origins: [selectedOrigin],
        destination_country: dest,
        customs_value_usd: Number(value),
      });
      setRes(mapDutyEstimate({
        code,
        status: 'Resolved',
        confidence: null,
        carrierDesc: response.hts_description || `HTS ${response.hts_code}`,
        rawTitle: response.hts_description || `HTS ${response.hts_code}`,
        ruling: 'No matching ruling records loaded.',
        origin: selectedOrigin,
        destination: dest,
        currency: 'USD',
        symbol: '$',
        value: Number(value),
        shippingMode: 'not specified',
        clarifyingQuestion: null,
        rounds: [],
        warnings: [],
      }, response, selectedOrigin));
    } catch (error) {
      setRes(null);
      onToast(error.message);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="space-y-4">
      <Card className="p-5 grid grid-cols-1 md:grid-cols-12 gap-3 items-end">
        <div className="md:col-span-3">
          <label className="block text-xs font-semibold text-[#4A433D] mb-1">HTS Code</label>
          <input value={code} onChange={(e) => setCode(e.target.value)} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm font-mono" />
        </div>
        <div className="md:col-span-2">
          <label className="block text-xs font-semibold text-[#4A433D] mb-1">Origin</label>
          <select value={origin} onChange={(e) => setOrigin(e.target.value)} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm bg-white">
            {COUNTRIES.map((c) => <option key={c.code} value={c.code}>{c.code} — {c.name}</option>)}
          </select>
        </div>
        <div className="md:col-span-2">
          <label className="block text-xs font-semibold text-[#4A433D] mb-1">Destination</label>
          <select value={dest} onChange={(e) => setDest(e.target.value)} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm bg-white">
            {DESTINATIONS.map((d) => <option key={d.code} value={d.code}>{d.code}</option>)}
          </select>
        </div>
        <div className="md:col-span-2">
          <label className="block text-xs font-semibold text-[#4A433D] mb-1">Customs Value</label>
          <input type="number" value={value} onChange={(e) => setValue(e.target.value)} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm font-mono" />
        </div>
        <Button className="md:col-span-3" onClick={() => run()} disabled={loading}>
          {loading ? 'Calculating…' : 'Calculate'}
        </Button>
      </Card>
      {res && <DecisionCard result={res} onCopy={(t, m) => onToast(m)} onOriginSwitch={(iso) => { setOrigin(iso); run(iso); }} />}
    </div>
  );
}

function LandedCostTool({ onToast }) {
  const [code, setCode] = useState('');
  const [value, setValue] = useState('10000');
  const [freight, setFreight] = useState('1200');
  const [insurance, setInsurance] = useState('150');
  const [origin, setOrigin] = useState('CN');
  const [res, setRes] = useState(null);
  const [loading, setLoading] = useState(false);

  const fAmt = Math.max(0, parseFloat(freight) || 0);
  const iAmt = Math.max(0, parseFloat(insurance) || 0);
  const totalLanded = res ? +(res.totalLandedCost + fAmt + iAmt).toFixed(2) : null;

  const estimate = async () => {
    setLoading(true);
    try {
      const response = await tariffApi.estimateDuty({
        hts_code: code,
        candidate_origins: [origin],
        destination_country: 'US',
        customs_value_usd: Number(value),
      });
      setRes(mapDutyEstimate({
        code,
        status: 'Duty Estimate',
        confidence: null,
        carrierDesc: response.hts_description || `HTS ${response.hts_code}`,
        rawTitle: response.hts_description || `HTS ${response.hts_code}`,
        ruling: 'No matching ruling records loaded.',
        origin,
        destination: 'US',
        currency: 'USD',
        symbol: '$',
        value: Number(value),
        shippingMode: 'not specified',
        clarifyingQuestion: null,
        rounds: [],
        warnings: [],
      }, response, origin));
    } catch (error) {
      setRes(null);
      onToast(error.message);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="space-y-4">
      <Card className="p-5 grid grid-cols-1 sm:grid-cols-5 gap-3 items-end">
        <div>
          <label className="block text-xs font-semibold text-[#4A433D] mb-1">US HTS Code</label>
          <input value={code} onChange={(e) => setCode(e.target.value)} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm font-mono" />
        </div>
        <div>
          <label className="block text-xs font-semibold text-[#4A433D] mb-1">Goods Value ($)</label>
          <input type="number" value={value} onChange={(e) => setValue(e.target.value)} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm font-mono" />
        </div>
        <div>
          <label className="block text-xs font-semibold text-[#4A433D] mb-1">Freight ($)</label>
          <input type="number" value={freight} onChange={(e) => setFreight(e.target.value)} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm font-mono" />
        </div>
        <div>
          <label className="block text-xs font-semibold text-[#4A433D] mb-1">Insurance ($)</label>
          <input type="number" value={insurance} onChange={(e) => setInsurance(e.target.value)} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm font-mono" />
        </div>
        <div>
          <label className="block text-xs font-semibold text-[#4A433D] mb-1">Origin</label>
          <select value={origin} onChange={(e) => setOrigin(e.target.value)} className="w-full rounded-lg border border-[#D8D1C7] px-2 py-2 text-xs bg-white">
              {COUNTRIES.slice(0, 5).map((c) => <option key={c.code} value={c.code}>{c.code}</option>)}
          </select>
        </div>
        <Button onClick={estimate} disabled={loading}>
          {loading ? 'Estimating…' : 'Estimate'}
        </Button>
      </Card>
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs">
        <Card className="p-4"><span className="text-[#6B625A] block">Goods Value</span><span className="font-mono text-lg font-bold">${(parseFloat(value) || 0).toLocaleString()}</span></Card>
        <Card className="p-4"><span className="text-[#6B625A] block">Duties & Fees</span><span className="font-mono text-lg font-bold text-[#E85D2A]">{res ? `$${res.totalDutiesAndFees.toFixed(2)}` : '—'}</span></Card>
        <Card className="p-4"><span className="text-[#6B625A] block">Freight + Ins.</span><span className="font-mono text-lg font-bold">${(fAmt + iAmt).toFixed(2)}</span></Card>
        <Card className="p-4 bg-[#1E1B18] text-white border-[#1E1B18]"><span className="text-[#A89F96] block">Total Landed Cost</span><span className="font-mono text-lg font-bold text-[#4ADE80]">{totalLanded == null ? '—' : `$${totalLanded.toLocaleString('en-US', { minimumFractionDigits: 2 })}`}</span></Card>
      </div>
      <p className="text-xs text-[#6B625A]">This estimate adds freight and insurance after the backend duty calculation; confirm the customs valuation basis for your shipment. HMF is not modeled.</p>
    </div>
  );
}

function HsValidatorTool({ onToast }) {
  const [input, setInput] = useState('8518.30.20.00');
  const [checked, setChecked] = useState(null);
  const [loading, setLoading] = useState(false);

  const run = async () => {
    setLoading(true);
    try {
      setChecked(await tariffApi.validateHsCode(input));
    } catch (error) {
      setChecked(null);
      onToast(error.message);
    } finally {
      setLoading(false);
    }
  };

  return (
    <Card className="p-5 space-y-4">
      <div className="flex flex-col sm:flex-row gap-2">
        <input value={input} onChange={(e) => setInput(e.target.value)} placeholder="Enter 4, 6, 8, or 10-digit HS/HTS code..." className="flex-1 rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm font-mono" />
        <Button onClick={run} disabled={loading}>{loading ? 'Checking…' : 'Validate Code'}</Button>
      </div>
      {checked && (
        <div className={`p-4 rounded-lg border text-sm space-y-1.5 ${checked.exists && checked.is_leaf ? 'bg-[#DCFCE7]/40 border-[#BBF7D0]' : checked.valid_format ? 'bg-[#FEF3C7]/40 border-[#FDE68A]' : 'bg-red-50 border-red-200'}`}>
          <div className="flex items-center gap-2 font-bold">
            {checked.exists && checked.is_leaf ? <CheckCircle2 className="w-4 h-4 text-[#15803D]" /> : <AlertTriangle className="w-4 h-4 text-[#B45309]" />}
            <span>{checked.message}</span>
          </div>
          {checked.node && <p className="text-xs text-[#4A433D]">{checked.node.description} • General Rate: <span className="font-mono font-bold">{checked.node.general_rate || 'Not stated'}</span></p>}
        </div>
      )}
    </Card>
  );
}

function CountryComparisonTool({ apiKey, onToast }) {
  const [title, setTitle] = useState('Wireless ANC earbuds');
  const [value, setValue] = useState('10000');
  const origins = ['CN', 'MX', 'VN'];
  const [results, setResults] = useState([]);
  const [loading, setLoading] = useState(false);

  const compareOrigins = async () => {
    setLoading(true);
    try {
      const classification = await tariffApi.classify(
        classificationRequest({ title, description: title, value, origin: 'CN', destination: 'US' }),
        apiKey,
      );
      if (classification.status !== 'COMPLETED' || !classification.final_hts_code) {
        setResults([]);
        const question = classification.clarification_questions?.[0]?.question;
        throw new Error(question || classification.audit_summary || `Classification status: ${classification.status}`);
      }
      const duty = await tariffApi.estimateDuty({
        hts_code: classification.final_hts_code,
        candidate_origins: origins,
        destination_country: 'US',
        customs_value_usd: Number(value),
      });
      setResults(duty.results);
    } catch (error) {
      onToast(error.message);
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="space-y-4">
      <Card className="p-5 flex flex-col sm:flex-row gap-3">
        <input value={title} onChange={(e) => setTitle(e.target.value)} className="flex-1 rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm" placeholder="Product description..." />
        <input type="number" value={value} onChange={(e) => setValue(e.target.value)} className="sm:w-36 rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm font-mono" placeholder="Value USD" />
        <Button onClick={compareOrigins} disabled={loading}>{loading ? 'Comparing…' : 'Compare origins'}</Button>
        <Button variant="secondary" disabled={!results.length} onClick={() => { downloadCsv('origin-comparison.csv', ['Origin', 'Code', 'Duty %', 'Total Duties USD', 'Landed Cost USD'], results.map((r) => [r.origin_country, r.hts_code, r.effective_duty_rate_pct, r.payable_duty_usd + r.merchandise_processing_fee_usd, r.landed_cost_usd])); onToast('Comparison CSV exported'); }}>
          <Download className="w-3.5 h-3.5" /> Export CSV
        </Button>
      </Card>
      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        {results.map((r) => (
          <Card key={r.origin_country} className="p-5 space-y-2">
            <div className="flex justify-between items-center">
              <span className="font-bold text-lg text-[#1E1B18]">{r.origin_country}</span>
              <StatusBadge variant={r.effective_duty_rate_pct < 5 ? 'emerald' : 'amber'}>{r.effective_duty_rate_pct}% duty</StatusBadge>
            </div>
            <div className="font-mono text-xs text-[#6B625A]">{r.hts_code}</div>
            <div className="font-mono text-2xl font-bold text-[#1E1B18]">${r.landed_cost_usd.toLocaleString('en-US', { minimumFractionDigits: 2 })}</div>
            <p className="text-xs text-[#6B625A]">Duties & Fees: <span className="font-mono font-semibold text-[#E85D2A]">${(r.payable_duty_usd + r.merchandise_processing_fee_usd).toFixed(2)}</span></p>
          </Card>
        ))}
      </div>
    </div>
  );
}

function ShopifyCheckerTool({ onToast }) {
  const [rows, setRows] = useState([]);

  const handleFile = (file) => {
    if (!file) return;
    const reader = new FileReader();
    reader.onload = (e) => {
      const lines = String(e.target?.result || '').replace(/^\uFEFF/, '').split(/\r?\n/).filter(Boolean);
      if (lines.length < 2) {
        onToast('CSV must contain a header row and at least one product row.');
        return;
      }
      const headers = lines[0].split(',').map((h) => h.trim().replace(/^"|"$/g, '').toLowerCase());
      const parsed = lines.slice(1, 11).map((line, i) => {
        const cols = line.split(',').map((c) => c.trim().replace(/^"|"$/g, ''));
        const get = (k) => { const idx = headers.findIndex((h) => h.includes(k)); return idx >= 0 ? cols[idx] || '' : ''; };
        const sku = get('sku') || `ROW-${i + 1}`;
        const title = get('title') || '';
        const desc = get('body') || get('desc') || '';
        const origin = get('origin') || get('country') || '';
        const issues = [];
        if (!title) issues.push('Missing title');
        if (!desc) issues.push('Missing description');
        if (!origin) issues.push('Missing origin');
        return { sku, title, desc, origin, issue: issues.length ? issues.join('; ') : 'Ready' };
      });
      setRows(parsed);
      onToast(`Checked ${parsed.length} Shopify rows (max 10 free preview)`);
    };
    reader.readAsText(file);
  };

  return (
    <Card className="p-5 space-y-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-xs text-[#6B625A]">Upload a Shopify product export CSV to audit up to 10 rows for missing customs attributes.</p>
        <label className="inline-flex items-center gap-2 px-3 py-1.5 rounded-lg bg-[#E85D2A] text-white text-xs font-medium cursor-pointer">
          <Upload className="w-3.5 h-3.5" /> Upload Shopify CSV
          <input type="file" accept=".csv,text/csv" className="hidden" onChange={(e) => handleFile(e.target.files?.[0])} />
        </label>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full text-xs text-left border border-[#E5E0D8] rounded-lg">
          <thead className="bg-[#FAF8F5] text-[#6B625A] uppercase">
            <tr><th className="p-2.5">SKU</th><th className="p-2.5">Title</th><th className="p-2.5">Origin</th><th className="p-2.5">Readiness Status</th></tr>
          </thead>
          <tbody className="divide-y divide-[#E5E0D8]">
            {rows.length ? rows.map((r, i) => (
              <tr key={i}>
                <td className="p-2.5 font-mono">{r.sku}</td>
                <td className="p-2.5 font-medium">{r.title || '—'}</td>
                <td className="p-2.5 font-mono">{r.origin || '—'}</td>
                <td className="p-2.5"><StatusBadge variant={r.issue === 'Ready' ? 'emerald' : 'amber'}>{r.issue}</StatusBadge></td>
              </tr>
            )) : (
              <tr><td className="p-4 text-center text-[#6B625A]" colSpan={4}>Upload a product CSV to see its readiness checks.</td></tr>
            )}
          </tbody>
        </table>
      </div>
    </Card>
  );
}

function HtsLookupTool({ onToast }) {
  const [query, setQuery] = useState('8518');
  const [matches, setMatches] = useState([]);
  const [hasSearched, setHasSearched] = useState(false);
  const [selected, setSelected] = useState(null);
  const [details, setDetails] = useState(null);
  const [loading, setLoading] = useState(false);

  const search = async () => {
    if (query.trim().length < 2) {
      onToast('Enter at least two characters to search the HTS dataset.');
      return;
    }
    setHasSearched(false);
    setMatches([]);
    setSelected(null);
    setDetails(null);
    setLoading(true);
    try {
      const response = await tariffApi.searchHsCodes(query.trim());
      setMatches(response.items);
      setHasSearched(true);
      setSelected(null);
      setDetails(null);
    } catch (error) {
      setMatches([]);
      setHasSearched(false);
      setSelected(null);
      setDetails(null);
      onToast(error.message);
    } finally {
      setLoading(false);
    }
  };

  const selectCode = async (item) => {
    setSelected(item);
    setDetails(null);
    try {
      setDetails(await tariffApi.getHsCode(item.code));
    } catch (error) {
      onToast(error.message);
    }
  };

  return (
    <div className="grid grid-cols-1 lg:grid-cols-12 gap-5">
      <Card className="lg:col-span-5 p-4 space-y-3">
        <div className="flex gap-2">
          <input value={query} onChange={(e) => setQuery(e.target.value)} placeholder="Keyword or HTS code..." className="flex-1 rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm" />
          <Button size="sm" onClick={search} disabled={loading}>{loading ? 'Searching…' : 'Search'}</Button>
        </div>
        <div className="space-y-1.5">
          {matches.map((item) => (
            <button key={item.code} onClick={() => selectCode(item)} className={`w-full text-left p-3 rounded-lg border text-xs cursor-pointer ${selected?.code === item.code ? 'bg-[#FFEDE6] border-[#E85D2A]' : 'border-[#E5E0D8] hover:bg-[#FAF8F5]'}`}>
              <div className="font-mono font-bold text-[#1E1B18]">{item.htsno || item.code}</div>
              <div className="text-[#6B625A] mt-0.5 line-clamp-2">{item.description}</div>
            </button>
          ))}
          {!loading && hasSearched && !matches.length && <p className="p-3 text-xs text-[#6B625A]">No matching HTS entries found.</p>}
        </div>
      </Card>
      <Card className="lg:col-span-7 p-5 space-y-3">
        {selected && (
          <>
            <div className="flex justify-between items-start border-b border-[#E5E0D8] pb-3">
              <div>
                <span className="font-mono text-2xl font-bold text-[#1E1B18]">{selected.htsno || selected.code}</span>
                <p className="text-sm text-[#4A433D] mt-1">{selected.description}</p>
              </div>
              <Button size="sm" variant="secondary" onClick={() => { navigator.clipboard?.writeText(selected.code); onToast(`Copied ${selected.code}`); }}>
                <Copy className="w-3.5 h-3.5" /> Copy
              </Button>
            </div>
            <div className="grid grid-cols-3 gap-2 text-xs">
              <div className="p-2.5 rounded bg-[#FAF8F5] border border-[#E5E0D8]"><span className="text-[#6B625A] block">General Rate</span><span className="font-mono font-bold">{selected.general_rate || 'Not stated'}</span></div>
              <div className="p-2.5 rounded bg-[#FAF8F5] border border-[#E5E0D8]"><span className="text-[#6B625A] block">Other Rate</span><span className="font-mono font-bold">{selected.other_rate || 'Not stated'}</span></div>
              <div className="p-2.5 rounded bg-[#FAF8F5] border border-[#E5E0D8]"><span className="text-[#6B625A] block">Units</span><span className="font-mono font-bold">{selected.units || 'Not stated'}</span></div>
            </div>
            {details?.node?.path && <p className="text-xs text-[#6B625A]">Path: {details.node.path}</p>}
            {details?.chapter_99_flags?.length > 0
              ? details.chapter_99_flags.map((flag) => <p key={flag.ch99_code} className="text-xs text-[#4A433D]">{flag.ch99_code}: {flag.description} ({flag.rate})</p>)
              : <p className="text-xs text-[#6B625A]">No applicable Chapter 99 measures are loaded for this code.</p>}
            {details?.legal_notes?.length > 0
              ? details.legal_notes.map((note) => <p key={note.note_ref} className="text-xs text-[#6B625A]">{note.note_ref}: {note.text_excerpt}</p>)
              : <p className="text-xs text-[#6B625A]">No legal notes are loaded for this code.</p>}
          </>
        )}
      </Card>
    </div>
  );
}

function CommercialInvoiceTool({ onToast }) {
  const [seller, setSeller] = useState('Acme Export Co., Nairobi, KE');
  const [buyer, setBuyer] = useState('Northwind Imports LLC, Austin, TX, US');
  const [items, setItems] = useState([{ desc: 'Wireless ANC Earbuds', hts: '8518.30.2000', qty: 100, unitPrice: 28.5 }]);
  const total = items.reduce((s, it) => s + (Number(it.qty) || 0) * (Number(it.unitPrice) || 0), 0).toFixed(2);

  return (
    <Card className="p-5 space-y-4">
      <div className="flex flex-wrap justify-between items-center gap-2">
        <StatusBadge variant="emerald" icon={ShieldCheck}>100% Client-Side — No PII sent to API</StatusBadge>
        <div className="font-mono text-lg font-bold text-[#1E1B18]">Total: ${total} USD</div>
      </div>
      <div className="grid sm:grid-cols-2 gap-3">
        <input value={seller} onChange={(e) => setSeller(e.target.value)} className="rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm" />
        <input value={buyer} onChange={(e) => setBuyer(e.target.value)} className="rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm" />
      </div>
      {items.map((it, i) => (
        <div key={i} className="grid grid-cols-12 gap-2">
          <input value={it.desc} onChange={(e) => setItems(items.map((x, idx) => idx === i ? { ...x, desc: e.target.value } : x))} className="col-span-5 rounded border border-[#D8D1C7] px-2.5 py-1.5 text-xs" />
          <input value={it.hts} onChange={(e) => setItems(items.map((x, idx) => idx === i ? { ...x, hts: e.target.value } : x))} className="col-span-3 rounded border border-[#D8D1C7] px-2.5 py-1.5 text-xs font-mono" />
          <input type="number" value={it.qty} onChange={(e) => setItems(items.map((x, idx) => idx === i ? { ...x, qty: e.target.value } : x))} className="col-span-2 rounded border border-[#D8D1C7] px-2 py-1.5 text-xs font-mono" />
          <input type="number" value={it.unitPrice} onChange={(e) => setItems(items.map((x, idx) => idx === i ? { ...x, unitPrice: e.target.value } : x))} className="col-span-2 rounded border border-[#D8D1C7] px-2 py-1.5 text-xs font-mono" />
        </div>
      ))}
      <div className="flex gap-2">
        <Button size="sm" variant="primary" onClick={() => { downloadCsv('commercial-invoice.csv', ['Description', 'HTS', 'Qty', 'Unit Price'], items.map((x) => [x.desc, x.hts, x.qty, x.unitPrice])); onToast('Invoice CSV downloaded'); }}>
          <Download className="w-3.5 h-3.5" /> Export CSV
        </Button>
        <Button size="sm" variant="secondary" onClick={() => window.print()}>
          <Printer className="w-3.5 h-3.5" /> Print PDF
        </Button>
      </div>
    </Card>
  );
}

const FREE_TOOLS_LIST = [
  { id: 'classify', name: 'HS Classifier', icon: Search, desc: 'Backend classification with GRI reasoning and clarification prompts.' },
  { id: 'us-hts-lookup', name: 'US HTS Code Lookup', icon: Layers, desc: 'Search keywords or exact codes preserving leading zeros.' },
  { id: 'duty-calculator', name: 'US Duty Calculator', icon: Calculator, desc: 'Estimate duties from loaded US HTS data; HMF is not modeled.' },
  { id: 'landed-cost', name: 'Landed Cost Estimator', icon: BarChart3, desc: 'Combine goods, duty, freight and insurance; verify valuation basis.' },
  { id: 'validator', name: 'HS Code Validator', icon: ShieldCheck, desc: 'Check 4/6/8/10-digit format & coverage status.' },
  { id: 'radar', name: 'Tariff Change Tracker', icon: RefreshCw, desc: 'Change feed is empty until historical tariff snapshots are loaded.' },
  { id: 'invoice', name: 'Commercial Invoice Generator', icon: FileText, desc: 'Client-side draft invoice with CSV & print PDF.' },
  { id: 'bulk', name: 'Bulk CSV Validator', icon: FileSpreadsheet, desc: 'Batch classify & validate SKUs with CSV export.' },
  { id: 'comparison', name: 'Country Tariff Comparison', icon: Globe, desc: 'Compare CN vs MX vs VN landed cost.' },
  { id: 'shopify', name: 'Shopify Product Checker', icon: Upload, desc: 'Check Shopify CSV exports for missing attributes.' },
];

function ConnectApiBanner({ title = 'Connect the TariffFlow API', subtitle = 'Classification requires a backend API key. Watchlist and webhook records are stored per key; tariff-change alerts are unavailable until historical tariff data is loaded.', onConfigure }) {
  return (
    <Card className="p-5 bg-[#1E1B18] text-[#FAF8F5] border-[#2B2520] flex flex-col md:flex-row md:items-center justify-between gap-4">
      <div className="space-y-1">
        <div className="flex items-center gap-2">
          <Sparkles className="w-4 h-4 text-[#E85D2A]" />
          <h3 className="text-sm font-bold text-white">{title}</h3>
        </div>
        <p className="text-xs text-[#A89F96] max-w-2xl">{subtitle}</p>
      </div>
      <Button variant="primary" size="sm" onClick={onConfigure} className="shrink-0">
        Configure API key <ArrowRight className="w-3.5 h-3.5" />
      </Button>
    </Card>
  );
}

// =============================================================================
// 7. MAIN APPLICATION SHELL
// =============================================================================
export default function App() {
  const [route, setRoute] = useState('home'); // home, classify, bulk, radar, history, developers, tools, pricing, how-it-works, industry, case-studies, resource, about
  const [activeTool, setActiveTool] = useState('us-hts-lookup');
  const [activeSubPage, setActiveSubPage] = useState('Fashion');
  const [openDropdown, setOpenDropdown] = useState(null);
  const [mobileMenu, setMobileMenu] = useState(false);
  const [toast, setToast] = useState('');
  const [backendError, setBackendError] = useState('');
  const [apiStatus, setApiStatus] = useState(null);
  const [usage, setUsage] = useState(null);
  const [workspaceError, setWorkspaceError] = useState('');
  const [apiKey, setApiKey] = useState(() => {
    try { return localStorage.getItem('tf_api_key') || ''; } catch (error) {
      console.warn('Could not read the saved TariffFlow API key from localStorage.', error);
      return '';
    }
  });

  const creditsRemaining = usage?.requests_remaining ?? 0;

  const refreshStatus = useCallback(async () => {
    try {
      setApiStatus(await tariffApi.status());
      setBackendError('');
    } catch (error) {
      setApiStatus(null);
      setBackendError(error.message);
    }
  }, []);

  useEffect(() => {
    let active = true;
    tariffApi.status()
      .then((status) => {
        if (active) {
          setApiStatus(status);
          setBackendError('');
        }
      })
      .catch((error) => {
        if (active) {
          setApiStatus(null);
          setBackendError(error.message);
        }
      });
    return () => { active = false; };
  }, []);
  useEffect(() => {
    try { localStorage.setItem('tf_api_key', apiKey); } catch (error) {
      console.warn('Could not persist the TariffFlow API key in localStorage.', error);
    }
  }, [apiKey]);

  // Classification history stays local because the backend has no history endpoint.
  const [classificationHistory, setClassificationHistory] = useState(() => {
    try {
      const saved = localStorage.getItem('tf_classification_history');
      if (saved) return JSON.parse(saved);
    } catch (error) {
      console.warn('Could not read local classification history.', error);
    }
    return [];
  });

  useEffect(() => {
    try { localStorage.setItem('tf_classification_history', JSON.stringify(classificationHistory)); } catch (error) {
      console.warn('Could not persist local classification history.', error);
    }
  }, [classificationHistory]);

  const recordHistory = (res) => {
    setClassificationHistory((prev) => [
      {
        id: `hist-${Date.now()}`,
        rawTitle: res.rawTitle,
        code: res.code,
        origin: res.origin,
        destination: res.destination,
        confidence: res.confidence,
        totalDutyPct: res.totalDutyPct,
        status: res.status,
        timestamp: res.timestamp,
      },
      ...prev.slice(0, 49),
    ]);
  };

  const [partsLibrary, setPartsLibrary] = useState([]);
  const [webhooks, setWebhooks] = useState([]);

  const refreshWorkspace = useCallback(async () => {
    if (!apiKey.trim()) {
      setUsage(null);
      setPartsLibrary([]);
      setWebhooks([]);
      setWorkspaceError('Add an API key to load usage, watchlist, and webhook subscriptions.');
      return;
    }
    try {
      const [usageData, watchlistData, webhookData] = await Promise.all([
        tariffApi.usage(apiKey),
        tariffApi.watchlist(apiKey),
        tariffApi.webhooks(apiKey),
      ]);
      setUsage(usageData);
      setPartsLibrary(watchlistData.map((item) => ({
        id: item.sku,
        sku: item.sku,
        title: item.product_description,
        code: item.hts_code,
        origin: item.origin_country || '—',
        dutyPct: null,
        status: item.status,
        lastVerified: item.saved_at,
        audit: [`Saved ${item.saved_at}`],
      })));
      setWebhooks(webhookData);
      setWorkspaceError('');
    } catch (error) {
      setUsage(null);
      setWorkspaceError(error.message);
    }
  }, [apiKey]);

  useEffect(() => { Promise.resolve().then(refreshWorkspace); }, [refreshWorkspace]);

  const showToast = useCallback((msg) => {
    setToast(msg);
    setTimeout(() => setToast((cur) => (cur === msg ? '' : cur)), 3200);
  }, []);

  const handleCopy = (text, label = 'Copied to clipboard') => {
    navigator.clipboard?.writeText(text);
    showToast(label);
  };

  const handleSaveToLibrary = async (res, customSku = '') => {
    if (!apiKey.trim()) {
      showToast('Add an API key in Developers before saving watchlist items.');
      return;
    }
    if (!res.classification?.final_hts_code) {
      showToast('Only completed backend classifications can be saved to the watchlist.');
      return;
    }
    try {
      const saved = await tariffApi.saveWatchlist({
        sku: customSku || `SKU-${Date.now()}`,
        product_description: res.rawTitle,
        hts_code: res.classification.final_hts_code,
        origin_country: res.origin,
        destination_country: res.destination,
        confidence: res.confidence,
        status: res.status,
      }, apiKey);
      setPartsLibrary((prev) => [{
        id: saved.sku,
        sku: saved.sku,
        title: saved.product_description,
        code: saved.hts_code,
        origin: saved.origin_country || '—',
        dutyPct: null,
        status: saved.status,
        lastVerified: saved.saved_at,
        audit: [`Saved ${saved.saved_at}`],
      }, ...prev.filter((item) => item.sku !== saved.sku)]);
      showToast(`Saved ${saved.sku} to the backend watchlist.`);
    } catch (error) {
      showToast(error.message);
    }
  };

  // Landing Page Sandbox State
  const [sandboxInput, setSandboxInput] = useState('Wireless ANC earbuds');
  const [sandboxOrigin, setSandboxOrigin] = useState('CN');
  const [sandboxDest, setSandboxDest] = useState('US');
  const [sandboxResult, setSandboxResult] = useState(null);
  const [sandboxLoading, setSandboxLoading] = useState(false);

  // /app/classify State
  const [clsForm, setClsForm] = useState({
    title: 'Aluminum EV battery housing',
    description: 'CNC machined aluminum enclosure for electric vehicle pack.',
    material: '6061 Aluminum',
    origin: 'CN',
    destination: 'US',
    value: '25000',
    currency: 'USD',
    shippingMode: 'ocean',
    sku: 'EV-HSG-09',
  });
  const [clsResult, setClsResult] = useState(null);
  const [clsLoading, setClsLoading] = useState(false);

  // /app/bulk State
  const [bulkStep, setBulkStep] = useState('review'); // upload | map | options | review | download
  const [bulkFileName, setBulkFileName] = useState('No file selected');
  const [bulkDelimiter, setBulkDelimiter] = useState(',');
  const [bulkRawHeaders, setBulkRawHeaders] = useState([]);
  const [bulkMapping, setBulkMapping] = useState({
    title: '',
    description: '',
    sku: '',
    handle: '',
    origin: '',
    price: '',
  });
  const [bulkOptions, setBulkOptions] = useState({
    destinations: ['US'],
    defaultOrigin: 'CN',
    threshold: 0.75,
  });
  const [bulkFilter, setBulkFilter] = useState('all');
  const [bulkProgress, setBulkProgress] = useState(0);
  const [bulkRunning, setBulkRunning] = useState(false);
  const [bulkDrawerRow, setBulkDrawerRow] = useState(null);
  const [bulkClarificationAnswer, setBulkClarificationAnswer] = useState('');
  const [bulkRows, setBulkRows] = useState([]);

  // Handle real client-side CSV upload with BOM strip & delimiter auto-detect
  const handleBulkCsvUpload = (file) => {
    if (!file) return;
    const reader = new FileReader();
    reader.onload = (e) => {
      const raw = String(e.target?.result || '').replace(/^\uFEFF/, '');
      const lines = raw.split(/\r?\n/).filter((l) => l.trim().length > 0);
      if (lines.length < 2) {
        showToast('CSV must contain a header row and at least one product row.');
        return;
      }
      const firstLine = lines[0];
      const delim = firstLine.includes('\t') ? '\t' : firstLine.includes(';') ? ';' : ',';
      const parseLine = (line) => {
        const cells = [];
        let value = '';
        let quoted = false;
        for (let i = 0; i < line.length; i += 1) {
          const char = line[i];
          if (char === '"' && quoted && line[i + 1] === '"') {
            value += '"';
            i += 1;
          } else if (char === '"') {
            quoted = !quoted;
          } else if (char === delim && !quoted) {
            cells.push(value.trim());
            value = '';
          } else {
            value += char;
          }
        }
        cells.push(value.trim());
        return cells;
      };
      const headers = parseLine(firstLine);
      setBulkDelimiter(delim);
      setBulkRawHeaders(headers);
      setBulkFileName(file.name);

      // Auto-detect Shopify export column names
      const findCol = (candidates) => headers.find((h) => candidates.some((c) => h.toLowerCase().includes(c))) || '';
      const mapped = {
        title: findCol(['title', 'product name', 'name']) || headers[0],
        description: findCol(['body', 'description', 'desc']),
        sku: findCol(['variant sku', 'sku']),
        handle: findCol(['handle']),
        origin: findCol(['origin', 'country']),
        price: findCol(['variant price', 'price']),
      };
      setBulkMapping(mapped);

      const parsedRows = lines.slice(1, 51).map((line, idx) => {
        const cols = parseLine(line);
        const source = Object.fromEntries(headers.map((header, i) => [
          header,
          (cols[i] || '').replace(/<[^>]+>/g, '').trim(),
        ]));
        const title = source[mapped.title] || `Product Row ${idx + 1}`;
        return {
          id: `up-${idx}-${Date.now()}`,
          source,
          sku: source[mapped.sku] || `SKU-${idx + 1}`,
          handle: source[mapped.handle] || '',
          title,
          customsDesc: '',
          hs6: '',
          origin: (source[mapped.origin] || bulkOptions.defaultOrigin).slice(0, 2).toUpperCase(),
          dest: 'US',
          value: Number(source[mapped.price]) || null,
          code: '—',
          confidence: null,
          dutyPct: null,
          status: 'Pending',
          highDuty: false,
          flags: [],
          ruling: 'No matching ruling records loaded.',
          clarifyingQuestion: null,
        };
      });
      setBulkRows(parsedRows);
      setBulkStep('map');
      showToast(`Parsed ${parsedRows.length} rows from ${file.name}; up to 50 rows are available for this MVP batch.`);
    };
    reader.onerror = () => showToast(`Could not read ${file.name}.`);
    reader.readAsText(file);
  };

  const handleBulkAccept = (id) => {
    setBulkRows((prev) => prev.map((r) => (r.id === id ? { ...r, status: 'Accepted' } : r)));
    showToast('Marked reviewed in this browser only; the backend classification is unchanged.');
  };

  const handleBulkAcceptAboveThreshold = () => {
    setBulkRows((prev) =>
      prev.map((r) => (r.confidence >= bulkOptions.threshold && (r.status === 'Needs review' || r.status === 'Auto-accepted') ? { ...r, status: 'Accepted' } : r))
    );
    showToast(`Marked qualifying rows reviewed locally (>= ${(bulkOptions.threshold * 100).toFixed(0)}% confidence).`);
  };

  const handleBulkClarify = async (id, answer) => {
    const row = bulkRows.find((item) => item.id === id);
    if (!row?.clarifyingQuestion || !answer.trim()) return;
    try {
      const form = {
        title: row.title,
        description: row.customsDesc || row.title,
        origin: row.origin,
        destination: row.dest,
        value: row.value,
        sku: row.sku,
      };
      const result = await classifyAndEstimate(form, apiKey, { [row.clarifyingQuestion]: answer });
      setBulkRows((prev) => prev.map((item) => item.id !== id ? item : {
        ...item,
        code: result.code,
        customsDesc: result.carrierDesc,
        confidence: result.confidence,
        dutyPct: result.dutyAvailable ? result.totalDutyPct : null,
        status: result.status === 'Resolved' ? 'Edited' : result.status === 'Needs Answer' ? 'Needs answer' : 'Failed',
        clarifyingQuestion: result.clarifyingQuestion,
        classification: result.classification,
      }));
      setBulkDrawerRow(null);
      setBulkClarificationAnswer('');
      showToast('The row was re-classified by the backend.');
    } catch (error) {
      showToast(error.message);
    }
  };

  // /app/radar State
  const [drawerSku, setDrawerSku] = useState(null);
  const [radarJurisdiction, setRadarJurisdiction] = useState('ALL');
  const [tariffChangeFeed, setTariffChangeFeed] = useState(null);
  const [radarLoading, setRadarLoading] = useState(false);

  const refreshRadar = useCallback(async () => {
    setRadarLoading(true);
    try {
      const [status, feed] = await Promise.all([
        tariffApi.status(),
        tariffApi.tariffChanges(radarJurisdiction === 'ALL' ? 'US' : radarJurisdiction),
      ]);
      setApiStatus(status);
      setBackendError('');
      setTariffChangeFeed(feed);
    } catch (error) {
      setTariffChangeFeed({ items: [], data_gap: true, message: error.message });
      setBackendError(error.message);
    } finally {
      setRadarLoading(false);
    }
  }, [radarJurisdiction]);

  useEffect(() => {
    if (route === 'radar') Promise.resolve().then(refreshRadar);
  }, [route, refreshRadar]);

  // /app/developers State
  const [newWebhookUrl, setNewWebhookUrl] = useState('');
  const [webhookLoading, setWebhookLoading] = useState(false);

  const subscribeWebhook = async () => {
    if (!apiKey.trim()) {
      showToast('Add a valid API key in Developers before subscribing.');
      return;
    }
    setWebhookLoading(true);
    try {
      const subscription = await tariffApi.subscribeWebhook({
        url: newWebhookUrl.trim(),
        events: ['tariff.rate_changed'],
      }, apiKey);
      setWebhooks((previous) => [subscription, ...previous]);
      setNewWebhookUrl('');
      showToast('Webhook subscription saved. Delivery is not active until a tariff-change source is loaded.');
    } catch (error) {
      showToast(error.message);
    } finally {
      setWebhookLoading(false);
    }
  };

  const deleteWatchlistItem = async (sku) => {
    try {
      await tariffApi.deleteWatchlist(sku, apiKey);
      setPartsLibrary((previous) => previous.filter((item) => item.sku !== sku));
      showToast(`Removed ${sku} from the watchlist.`);
    } catch (error) {
      showToast(error.message);
    }
  };

  const runSandbox = async (overrides = {}) => {
    const origin = overrides.origin || sandboxOrigin;
    const destination = overrides.destination || sandboxDest;
    if (overrides.origin) setSandboxOrigin(overrides.origin);
    setSandboxLoading(true);
    try {
      const result = await classifyAndEstimate({
        title: sandboxInput,
        description: sandboxInput,
        origin,
        destination,
        value: 10000,
      }, apiKey, overrides.clarificationAnswer && sandboxResult?.clarifyingQuestion
        ? { [sandboxResult.clarifyingQuestion]: overrides.clarificationAnswer }
        : {});
      setSandboxResult(result);
      if (result.status === 'Resolved') recordHistory(result);
    } catch (error) {
      showToast(error.message);
    } finally {
      setSandboxLoading(false);
    }
  };

  const runClassify = async (overrides = {}) => {
    const merged = { ...clsForm, ...overrides };
    setClsForm((form) => ({ ...form, ...overrides }));
    const answers = overrides.clarificationAnswer && clsResult?.clarifyingQuestion
      ? { [clsResult.clarifyingQuestion]: overrides.clarificationAnswer }
      : {};
    setClsLoading(true);
    try {
      const result = await classifyAndEstimate(merged, apiKey, answers);
      setClsResult(result);
      if (result.status === 'Resolved') recordHistory(result);
    } catch (error) {
      showToast(error.message);
    } finally {
      setClsLoading(false);
    }
  };

  const runBulkBatch = async () => {
    if (!apiKey.trim()) {
      showToast('Add a valid API key in Developers before running a batch.');
      return;
    }
    if (!bulkRows.length) {
      showToast('Upload a CSV with at least one product before running a batch.');
      return;
    }
    setBulkRunning(true);
    setBulkProgress(0);
    try {
      const rows = bulkRows.map((row) => {
        const source = row.source || {};
        const title = source[bulkMapping.title] || row.title;
        const description = source[bulkMapping.description] || title;
        const origin = (source[bulkMapping.origin] || bulkOptions.defaultOrigin).slice(0, 2).toUpperCase();
        const value = Number(source[bulkMapping.price]) || null;
        return { ...row, title, description, origin, value, dest: 'US' };
      });
      setBulkRows(rows.map((row) => ({ ...row, status: 'Pending', error: null })));
      const updated = [...rows];
      for (let start = 0; start < rows.length; start += 25) {
        const chunk = rows.slice(start, start + 25);
        const response = await tariffApi.classifyBatch({
          items: chunk.map((row) => classificationRequest({
            title: row.title,
            description: row.description,
            origin: row.origin,
            destination: row.dest,
            value: row.value,
            sku: row.sku,
          })),
        }, apiKey);
        for (const item of response.results) {
          const index = start + item.index;
          const row = chunk[item.index];
          if (!item.result) {
            updated[index] = { ...row, status: 'Failed', error: item.error || 'Classification failed.' };
            continue;
          }
          let result = mapClassificationResult(item.result, row);
          if (result.status === 'Resolved' && row.value > 0) {
            try {
              const duty = await tariffApi.estimateDuty({
                hts_code: item.result.final_hts_code,
                candidate_origins: [row.origin],
                destination_country: 'US',
                customs_value_usd: row.value,
              });
              result = mapDutyEstimate(result, duty, row.origin);
            } catch (error) {
              result = { ...result, dutyGap: error.message };
            }
          }
          const resolved = result.status === 'Resolved';
          updated[index] = {
            ...row,
            code: result.code,
            customsDesc: result.carrierDesc,
            hs6: result.code.replace(/\D/g, '').slice(0, 6),
            confidence: result.confidence,
            dutyPct: result.dutyAvailable ? result.totalDutyPct : null,
            status: resolved
              ? (result.confidence >= bulkOptions.threshold ? 'Auto-accepted' : 'Needs review')
              : result.status === 'Needs Answer' ? 'Needs answer' : 'Failed',
            highDuty: result.dutyAvailable && result.totalDutyPct >= 10,
            flags: (result.dutyResponse?.results?.[0]?.components || [])
              .filter((component) => ['SECTION_301', 'SECTION_232'].includes(component.component_type))
              .map((component) => component.component_type.replace('_', ' ')),
            ruling: result.ruling,
            clarifyingQuestion: result.clarifyingQuestion,
            classification: item.result,
            error: result.dutyGap && !result.dutyAvailable ? result.dutyGap : null,
          };
        }
        setBulkRows(updated.slice());
        setBulkProgress(Math.round((Math.min(start + chunk.length, rows.length) / rows.length) * 100));
      }
      showToast(`Backend classified ${rows.length} row(s). Review unresolved classifications and data gaps.`);
      setBulkStep('review');
    } catch (error) {
      showToast(error.message);
    } finally {
      setBulkRunning(false);
    }
  };

  const filteredBulk = useMemo(() => {
    if (bulkFilter === 'resolved') {
      return bulkRows.filter((r) => r.status === 'Auto-accepted' || r.status === 'Accepted' || r.status === 'Edited');
    }
    if (bulkFilter === 'needs') {
      return bulkRows.filter((r) => r.status === 'Needs answer' || r.status === 'Needs review');
    }
    if (bulkFilter === 'high') {
      return bulkRows.filter((r) => r.highDuty || (r.flags || []).includes('Sec. 301'));
    }
    return bulkRows;
  }, [bulkRows, bulkFilter]);

  const navMenus = {
    industries: ['Fashion', 'Food & Drink', 'Retail & Homewear', 'Health & Beauty', 'Manufacturing & Engineering', 'Electricals & Electronics'],
    resources: ['Blog', 'Guides', 'Workshops'],
    about: ['What we do', 'Contact us'],
  };

  const openTool = (toolId) => {
    setOpenDropdown(null);
    if (toolId === 'classify') {
      setRoute('classify');
    } else if (toolId === 'bulk' || toolId === 'radar') {
      setRoute(toolId);
    } else {
      setActiveTool(toolId);
      setRoute('tools');
    }
  };

  const navigateSub = (targetRoute, sub = '') => {
    setOpenDropdown(null);
    setMobileMenu(false);
    if (sub) setActiveSubPage(sub);
    setRoute(targetRoute);
  };

  return (
    <div className="min-h-screen flex flex-col bg-[#FAF8F5] text-[#1E1B18] font-sans">
      {/* Top Navigation Header */}
      <header className="sticky top-0 z-40 bg-[#FAF8F5]/95 backdrop-blur border-b border-[#E5E0D8]">
        <div className="max-w-7xl mx-auto px-4 sm:px-6 h-16 flex items-center justify-between gap-3">
          <button
            onClick={() => navigateSub('home')}
            className="flex items-center gap-2 font-bold text-lg text-[#1E1B18] cursor-pointer shrink-0"
          >
            <div className="w-8 h-8 rounded-lg bg-[#1E1B18] text-[#E85D2A] flex items-center justify-center">
              <Layers className="w-5 h-5" />
            </div>
            <span>Tariff<span className="text-[#E85D2A]">Flow</span></span>
          </button>

          <nav className="hidden xl:flex items-center gap-0.5 text-xs font-medium">
            <button onClick={() => navigateSub('classify')} className={`px-2.5 py-1.5 rounded-lg cursor-pointer ${route === 'classify' ? 'bg-[#1E1B18] text-white' : 'text-[#4A433D] hover:bg-[#F0ECE6]'}`}>
              Product
            </button>
            <button onClick={() => navigateSub('how-it-works')} className={`px-2.5 py-1.5 rounded-lg cursor-pointer ${route === 'how-it-works' ? 'bg-[#1E1B18] text-white' : 'text-[#4A433D] hover:bg-[#F0ECE6]'}`}>
              How it Works
            </button>

            {/* Industries Dropdown */}
            <div className="relative">
              <button
                onClick={() => setOpenDropdown(openDropdown === 'industries' ? null : 'industries')}
                className={`px-2.5 py-1.5 rounded-lg inline-flex items-center gap-1 cursor-pointer ${route === 'industry' ? 'bg-[#1E1B18] text-white' : 'text-[#4A433D] hover:bg-[#F0ECE6]'}`}
              >
                Industries <ChevronDown className="w-3.5 h-3.5" />
              </button>
              {openDropdown === 'industries' && (
                <div className="absolute left-0 mt-1 w-56 bg-white border border-[#E5E0D8] rounded-xl shadow-lg py-1.5 z-50">
                  {navMenus.industries.map((ind) => (
                    <button key={ind} onClick={() => navigateSub('industry', ind)} className="w-full text-left px-3.5 py-2 text-xs text-[#1E1B18] hover:bg-[#FAF8F5] hover:text-[#E85D2A] cursor-pointer">
                      {ind}
                    </button>
                  ))}
                </div>
              )}
            </div>

            <button onClick={() => navigateSub('case-studies')} className={`px-2.5 py-1.5 rounded-lg cursor-pointer ${route === 'case-studies' ? 'bg-[#1E1B18] text-white' : 'text-[#4A433D] hover:bg-[#F0ECE6]'}`}>
              Case Studies
            </button>

            {/* Resources Dropdown */}
            <div className="relative">
              <button
                onClick={() => setOpenDropdown(openDropdown === 'resources' ? null : 'resources')}
                className={`px-2.5 py-1.5 rounded-lg inline-flex items-center gap-1 cursor-pointer ${route === 'resource' ? 'bg-[#1E1B18] text-white' : 'text-[#4A433D] hover:bg-[#F0ECE6]'}`}
              >
                Resources <ChevronDown className="w-3.5 h-3.5" />
              </button>
              {openDropdown === 'resources' && (
                <div className="absolute left-0 mt-1 w-44 bg-white border border-[#E5E0D8] rounded-xl shadow-lg py-1.5 z-50">
                  {navMenus.resources.map((res) => (
                    <button key={res} onClick={() => navigateSub('resource', res)} className="w-full text-left px-3.5 py-2 text-xs text-[#1E1B18] hover:bg-[#FAF8F5] hover:text-[#E85D2A] cursor-pointer">
                      {res}
                    </button>
                  ))}
                </div>
              )}
            </div>

            {/* About Us Dropdown */}
            <div className="relative">
              <button
                onClick={() => setOpenDropdown(openDropdown === 'about' ? null : 'about')}
                className={`px-2.5 py-1.5 rounded-lg inline-flex items-center gap-1 cursor-pointer ${route === 'about' ? 'bg-[#1E1B18] text-white' : 'text-[#4A433D] hover:bg-[#F0ECE6]'}`}
              >
                About Us <ChevronDown className="w-3.5 h-3.5" />
              </button>
              {openDropdown === 'about' && (
                <div className="absolute left-0 mt-1 w-44 bg-white border border-[#E5E0D8] rounded-xl shadow-lg py-1.5 z-50">
                  {navMenus.about.map((item) => (
                    <button key={item} onClick={() => navigateSub('about', item)} className="w-full text-left px-3.5 py-2 text-xs text-[#1E1B18] hover:bg-[#FAF8F5] hover:text-[#E85D2A] cursor-pointer">
                      {item}
                    </button>
                  ))}
                </div>
              )}
            </div>

            <button onClick={() => navigateSub('tools')} className={`px-2.5 py-1.5 rounded-lg cursor-pointer ${route === 'tools' ? 'bg-[#1E1B18] text-white' : 'text-[#4A433D] hover:bg-[#F0ECE6]'}`}>
              Free Trade Tools
            </button>
            <button onClick={() => navigateSub('bulk')} className={`px-2.5 py-1.5 rounded-lg inline-flex items-center gap-1 cursor-pointer ${route === 'bulk' ? 'bg-[#1E1B18] text-white' : 'text-[#4A433D] hover:bg-[#F0ECE6]'}`}>
              Bulk CSV
            </button>
            <button onClick={() => navigateSub('radar')} className={`px-2.5 py-1.5 rounded-lg inline-flex items-center gap-1 cursor-pointer ${route === 'radar' ? 'bg-[#1E1B18] text-white' : 'text-[#4A433D] hover:bg-[#F0ECE6]'}`}>
              Radar
            </button>
            <button onClick={() => navigateSub('history')} className={`px-2.5 py-1.5 rounded-lg inline-flex items-center gap-1 cursor-pointer ${route === 'history' ? 'bg-[#1E1B18] text-white' : 'text-[#4A433D] hover:bg-[#F0ECE6]'}`}>
              History
            </button>
            <button onClick={() => navigateSub('pricing')} className={`px-2.5 py-1.5 rounded-lg cursor-pointer ${route === 'pricing' ? 'bg-[#1E1B18] text-white' : 'text-[#4A433D] hover:bg-[#F0ECE6]'}`}>
              Pricing
            </button>
          </nav>

          <div className="flex items-center gap-2 shrink-0">
            <div className="hidden sm:flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-white border border-[#E5E0D8] text-xs font-mono">
              <span className={`w-2 h-2 rounded-full ${apiStatus ? 'bg-[#16A34A]' : 'bg-[#D97706]'}`} />
              <span>{apiStatus ? (usage ? `${usage.tier} • ${creditsRemaining.toLocaleString()} remaining` : 'API online • add key') : 'API offline'}</span>
            </div>
            <button
              onClick={() => setMobileMenu((m) => !m)}
              className="xl:hidden p-2 rounded-lg border border-[#E5E0D8] bg-white text-[#1E1B18]"
              aria-label="Toggle menu"
            >
              {mobileMenu ? <X className="w-5 h-5" /> : <Menu className="w-5 h-5" />}
            </button>
          </div>
        </div>

        {mobileMenu && (
          <div className="xl:hidden border-t border-[#E5E0D8] bg-white px-4 py-3 space-y-1 text-sm">
            <button onClick={() => navigateSub('classify')} className="w-full text-left px-3 py-2 rounded-lg hover:bg-[#FAF8F5]">Product</button>
            <button onClick={() => navigateSub('how-it-works')} className="w-full text-left px-3 py-2 rounded-lg hover:bg-[#FAF8F5]">How it Works</button>
            <button onClick={() => navigateSub('industry', 'Fashion')} className="w-full text-left px-3 py-2 rounded-lg hover:bg-[#FAF8F5]">Industries</button>
            <button onClick={() => navigateSub('case-studies')} className="w-full text-left px-3 py-2 rounded-lg hover:bg-[#FAF8F5]">Case Studies</button>
            <button onClick={() => navigateSub('resource', 'Blog')} className="w-full text-left px-3 py-2 rounded-lg hover:bg-[#FAF8F5]">Resources</button>
            <button onClick={() => navigateSub('about', 'What we do')} className="w-full text-left px-3 py-2 rounded-lg hover:bg-[#FAF8F5]">About Us</button>
            <button onClick={() => navigateSub('tools')} className="w-full text-left px-3 py-2 rounded-lg hover:bg-[#FAF8F5]">Free Trade Tools</button>
            <button onClick={() => navigateSub('bulk')} className="w-full text-left px-3 py-2 rounded-lg hover:bg-[#FAF8F5]">Bulk CSV</button>
            <button onClick={() => navigateSub('radar')} className="w-full text-left px-3 py-2 rounded-lg hover:bg-[#FAF8F5]">Radar</button>
            <button onClick={() => navigateSub('history')} className="w-full text-left px-3 py-2 rounded-lg hover:bg-[#FAF8F5]">Classification History</button>
            <button onClick={() => navigateSub('pricing')} className="w-full text-left px-3 py-2 rounded-lg hover:bg-[#FAF8F5]">Pricing</button>
          </div>
        )}
      </header>

      {/* Main Content */}
      <main className="flex-1">
        {backendError && (
          <div role="alert" className="max-w-7xl mx-auto mt-4 px-4 sm:px-6">
            <Card className="p-3 bg-[#FEF3C7] border-[#F59E0B] flex flex-wrap items-center justify-between gap-2 text-xs text-[#92400E]">
              <span><strong>TariffFlow API unavailable.</strong> {backendError}</span>
              <Button size="sm" variant="secondary" onClick={refreshStatus}>Retry connection</Button>
            </Card>
          </div>
        )}
        {/* A. LANDING PAGE (/) */}
        {route === 'home' && (
          <div>
            <section className="max-w-7xl mx-auto px-4 sm:px-6 pt-10 pb-14 space-y-8">
              {/* Hero Copy */}
              <div className="max-w-3xl space-y-4">
                <h1 className="text-3xl sm:text-5xl font-bold tracking-tight text-[#1E1B18] leading-tight">
                  Find your HS codes with confidence, and see why it's right.
                </h1>
                <p className="text-base sm:text-lg text-[#4A433D] leading-relaxed">
                  Submit product details to the connected backend for a classification, its available reasoning, confidence, clarification questions, and a US duty estimate when data coverage allows.
                </p>
              </div>

              {/* Bottleneck-Solver Value Strip */}
              <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
                {[
                  { title: 'Review the Reasoning', desc: 'Inspect the backend GRI trail; citations depend on available ingested records.' },
                  { title: 'Coverage-Aware Duty Estimates', desc: 'US estimates use loaded tariff data. Chapter 99 coverage is currently unavailable; HMF is not modeled.' },
                  { title: 'Clarify Missing Details', desc: 'The backend can ask for missing product facts rather than silently assuming them.' },
                  { title: 'Connect Your API Key', desc: 'Use your configured backend key to classify, validate, compare origins & export CSVs.' },
                ].map((p) => (
                  <div key={p.title} className="bg-white border border-[#E5E0D8] rounded-xl p-4">
                    <div className="flex items-center gap-1.5 text-sm font-bold text-[#1E1B18]">
                      <CheckCircle2 className="w-4 h-4 text-[#16A34A] shrink-0" />
                      <span>{p.title}</span>
                    </div>
                    <p className="text-xs text-[#6B625A] mt-1 leading-relaxed">{p.desc}</p>
                  </div>
                ))}
              </div>

              {/* Live Interactive "Try Without Signup" Sandbox */}
              <Card className="p-5 sm:p-6 bg-white space-y-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div>
                    <h2 className="text-base font-bold text-[#1E1B18]">Backend Classification Sandbox</h2>
                    <p className="text-xs text-[#6B625A]">Connect an API key in Developers, then enter a product to request a live classification and available duty estimate.</p>
                  </div>
                  <div className="flex flex-wrap gap-1.5">
                    {['Wireless ANC earbuds', 'Aluminum EV battery housing', "Men's waterproof nylon windbreaker"].map((chip) => (
                      <button
                        key={chip}
                        onClick={() => {
                          setSandboxInput(chip);
                          setSandboxResult(null);
                        }}
                        className="text-xs px-2.5 py-1 rounded-full bg-[#FAF8F5] hover:bg-[#FFEDE6] border border-[#E5E0D8] hover:border-[#E85D2A] text-[#1E1B18] transition-colors cursor-pointer"
                      >
                        {chip}
                      </button>
                    ))}
                  </div>
                </div>

                <div className="grid grid-cols-1 md:grid-cols-12 gap-3">
                  <input
                    value={sandboxInput}
                    onChange={(e) => setSandboxInput(e.target.value)}
                    className="md:col-span-6 rounded-lg border border-[#D8D1C7] px-3.5 py-2.5 text-sm focus:border-[#E85D2A] outline-none"
                    placeholder="Paste product title or messy supplier description..."
                  />
                  <select value={sandboxOrigin} onChange={(e) => setSandboxOrigin(e.target.value)} className="md:col-span-2 rounded-lg border border-[#D8D1C7] px-3 py-2.5 text-sm bg-white">
                    {COUNTRIES.slice(0, 6).map((c) => <option key={c.code} value={c.code}>Origin: {c.code}</option>)}
                  </select>
                  <select value={sandboxDest} onChange={(e) => setSandboxDest(e.target.value)} className="md:col-span-2 rounded-lg border border-[#D8D1C7] px-3 py-2.5 text-sm bg-white">
                    {DESTINATIONS.map((d) => <option key={d.code} value={d.code}>Dest: {d.code}</option>)}
                  </select>
                  <Button className="md:col-span-2" onClick={runSandbox} disabled={sandboxLoading}>
                    {sandboxLoading ? 'Classifying…' : 'Classify Now'}
                  </Button>
                </div>

                <DecisionCard
                  result={sandboxResult}
                  busy={sandboxLoading}
                  onCopy={handleCopy}
                  onOriginSwitch={(iso) => runSandbox({ origin: iso })}
                  onClarifySubmit={(ans) => runSandbox({ clarificationAnswer: ans })}
                  onSaveToLibrary={(r) => handleSaveToLibrary(r)}
                />
              </Card>

              {/* Comparison Table */}
              <div className="pt-6">
                <h2 className="text-2xl font-bold text-[#1E1B18] mb-4">TariffFlow MVP Coverage</h2>
                <Card className="overflow-x-auto">
                  <table className="w-full text-sm text-left">
                    <thead className="bg-[#1E1B18] text-[#FAF8F5] text-xs uppercase">
                      <tr>
                        <th className="p-4">Capability</th>
                        <th className="p-4 text-[#FDBA74]">Available now</th>
                        <th className="p-4">Data / service dependency</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[#E5E0D8]">
                      <tr><td className="p-4 font-medium">Classification</td><td className="p-4 text-[#15803D] font-semibold">Backend GRI reasoning and clarification flow</td><td className="p-4">Requires a valid API key and configured Gemini service</td></tr>
                      <tr><td className="p-4 font-medium">US Duty Estimate</td><td className="p-4 text-[#15803D] font-semibold">HTS rates and modeled fees from loaded data</td><td className="p-4">No Chapter 99 overlays currently loaded; HMF not modeled</td></tr>
                      <tr><td className="p-4 font-medium">Watchlist / Webhooks</td><td className="p-4 text-[#15803D] font-semibold">Stored per API key</td><td className="p-4">Webhook delivery awaits a tariff-change event source</td></tr>
                    </tbody>
                  </table>
                </Card>
              </div>

              {/* Compact Free Trade Tools Grid */}
              <div className="pt-6">
                <h2 className="text-2xl font-bold text-[#1E1B18] mb-4">Free Trade Tools</h2>
                <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-3">
                  {FREE_TOOLS_LIST.map((t) => (
                    <button
                      key={t.id}
                      onClick={() => openTool(t.id)}
                      className="text-left bg-white border border-[#E5E0D8] rounded-xl p-4 hover:border-[#E85D2A] transition-colors cursor-pointer"
                    >
                      <t.icon className="w-5 h-5 text-[#E85D2A] mb-2" />
                      <h3 className="text-sm font-semibold text-[#1E1B18]">{t.name}</h3>
                      <p className="text-xs text-[#6B625A] mt-1">{t.desc}</p>
                    </button>
                  ))}
                </div>
              </div>
            </section>
          </div>
        )}

        {/* B. WORKSPACE: SINGLE CLASSIFIER & DUTY STACK (/app/classify) */}
        {route === 'classify' && (
          <div className="max-w-7xl mx-auto px-4 sm:px-6 py-8">
            <div className="mb-6 flex flex-wrap items-center justify-between gap-2">
              <div>
                <h1 className="text-2xl font-bold text-[#1E1B18]">Single Classifier & Duty Stack Analyzer</h1>
                <p className="text-xs text-[#6B625A]">Endpoint: <span className="font-mono">/v1/classify</span> via secure server proxy</p>
              </div>
              <StatusBadge variant="dark">Live backend classification</StatusBadge>
            </div>

            <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
              {/* Left Input Panel */}
              <Card className="lg:col-span-5 p-5 space-y-4 h-fit">
                <div>
                  <label className="block text-xs font-semibold text-[#4A433D] mb-1">Product Title *</label>
                  <input value={clsForm.title} onChange={(e) => setClsForm({ ...clsForm, title: e.target.value })} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm" />
                </div>
                <div>
                  <label className="block text-xs font-semibold text-[#4A433D] mb-1">Description</label>
                  <textarea rows={3} value={clsForm.description} onChange={(e) => setClsForm({ ...clsForm, description: e.target.value })} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm" />
                </div>
                <div className="grid grid-cols-2 gap-3">
                  <div>
                    <label className="block text-xs font-semibold text-[#4A433D] mb-1">Material</label>
                    <input value={clsForm.material} onChange={(e) => setClsForm({ ...clsForm, material: e.target.value })} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm" />
                  </div>
                  <div>
                    <label className="block text-xs font-semibold text-[#4A433D] mb-1">SKU Code</label>
                    <input value={clsForm.sku} onChange={(e) => setClsForm({ ...clsForm, sku: e.target.value })} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm font-mono" />
                  </div>
                </div>
                <div className="grid grid-cols-2 gap-3">
                  <div>
                    <label className="block text-xs font-semibold text-[#4A433D] mb-1">Origin Country</label>
                    <select value={clsForm.origin} onChange={(e) => setClsForm({ ...clsForm, origin: e.target.value })} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm bg-white">
                      {COUNTRIES.map((c) => <option key={c.code} value={c.code}>{c.name} ({c.code})</option>)}
                    </select>
                  </div>
                  <div>
                    <label className="block text-xs font-semibold text-[#4A433D] mb-1">Destination Market</label>
                    <select value={clsForm.destination} onChange={(e) => setClsForm({ ...clsForm, destination: e.target.value })} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm bg-white">
                      {DESTINATIONS.map((d) => <option key={d.code} value={d.code}>{d.name}</option>)}
                    </select>
                  </div>
                </div>
                <div className="grid grid-cols-2 gap-3">
                  <div>
                    <label className="block text-xs font-semibold text-[#4A433D] mb-1">Declared Value ({clsForm.currency})</label>
                    <input type="number" value={clsForm.value} onChange={(e) => setClsForm({ ...clsForm, value: e.target.value })} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm font-mono" />
                  </div>
                  <div>
                    <label className="block text-xs font-semibold text-[#4A433D] mb-1">Shipping Mode (context only; HMF not modeled)</label>
                    <div className="grid grid-cols-2 gap-1.5">
                      <button type="button" onClick={() => setClsForm({ ...clsForm, shippingMode: 'air' })} className={`py-2 px-2 rounded-lg border text-xs font-medium flex items-center justify-center gap-1 cursor-pointer ${clsForm.shippingMode === 'air' ? 'bg-[#1E1B18] text-white border-[#1E1B18]' : 'bg-[#FAF8F5] text-[#4A433D] border-[#D8D1C7]'}`}>
                        <Plane className="w-3.5 h-3.5" /> Air
                      </button>
                      <button type="button" onClick={() => setClsForm({ ...clsForm, shippingMode: 'ocean' })} className={`py-2 px-2 rounded-lg border text-xs font-medium flex items-center justify-center gap-1 cursor-pointer ${clsForm.shippingMode === 'ocean' ? 'bg-[#1E1B18] text-white border-[#1E1B18]' : 'bg-[#FAF8F5] text-[#4A433D] border-[#D8D1C7]'}`}>
                        <Ship className="w-3.5 h-3.5" /> Ocean
                      </button>
                    </div>
                  </div>
                </div>
                <Button className="w-full" onClick={() => runClassify()} disabled={clsLoading}>
                  {clsLoading ? <RefreshCw className="w-4 h-4 animate-spin" /> : <Search className="w-4 h-4" />}
                  {clsLoading ? 'Classifying…' : 'Run Classification'}
                </Button>
              </Card>

              {/* Right Audit-Defensible Decision Panel */}
              <div className="lg:col-span-7 space-y-4">
                <DecisionCard
                  result={clsResult}
                  busy={clsLoading}
                  onCopy={handleCopy}
                  onOriginSwitch={(iso) => runClassify({ origin: iso })}
                  onClarifySubmit={(ans) => runClassify({ clarificationAnswer: ans })}
                  onSaveToLibrary={(r) => handleSaveToLibrary(r, clsForm.sku)}
                />
                <ConnectApiBanner
                  onConfigure={() => setRoute('developers')}
                  title="Want to classify your entire product catalog at once?"
                  subtitle="Upload a catalog to send real classification requests to the configured backend. Batches are chunked at the API limit of 25 products."
                />
              </div>
            </div>
          </div>
        )}

        {/* C. WORKSPACE: BULK CSV CLASSIFIER (/app/bulk) — PRO ONLY */}
        {route === 'bulk' && (
          <div className="max-w-7xl mx-auto px-4 sm:px-6 py-8 space-y-5">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <div className="flex items-center gap-2">
                  <h1 className="text-2xl font-bold text-[#1E1B18]">CSV Bulk Classifier</h1>
                </div>
                <p className="text-xs text-[#6B625A]">
                  Upload → Map columns → Run (<span className="font-mono">/v1/classify/batch</span>, up to 25 rows/request) → Review → Download.
                </p>
              </div>
              <div className="flex gap-2">
                <Button size="sm" variant="secondary" onClick={() => { downloadCsv('tariffflow-shopify-template.csv', ['Handle', 'Title', 'Body (HTML)', 'Variant SKU', 'Country of Origin', 'Variant Price'], [['wireless-anc-earbuds', 'Wireless ANC earbuds', '<p>Bluetooth earphones with mic</p>', 'EAR-101', 'CN', '49.99']]); showToast('Shopify-format sample CSV downloaded'); }}>
                  <Download className="w-3.5 h-3.5" /> Sample CSV
                </Button>
                <Button size="sm" variant="primary" onClick={runBulkBatch} disabled={bulkRunning}>
                  {bulkRunning ? <RefreshCw className="w-3.5 h-3.5 animate-spin" /> : <Upload className="w-3.5 h-3.5" />}
                  {bulkRunning ? `Classifying (${bulkProgress}%)...` : 'Run Batch Job'}
                </Button>
              </div>
            </div>

            {/* 5-Step Flow Stepper */}
            <div className="flex flex-wrap gap-1.5 border-b border-[#E5E0D8] pb-3">
              {[
                { id: 'upload', label: '1. Upload' },
                { id: 'map', label: '2. Map Columns' },
                { id: 'options', label: '3. Run Options' },
                { id: 'review', label: '4. Review Table' },
                { id: 'download', label: '5. Download' },
              ].map((st) => (
                <button
                  key={st.id}
                  onClick={() => setBulkStep(st.id)}
                  className={`px-3 py-1.5 rounded-lg text-xs font-semibold border cursor-pointer transition-colors ${
                    bulkStep === st.id ? 'bg-[#1E1B18] text-white border-[#1E1B18]' : 'bg-white text-[#4A433D] border-[#D8D1C7] hover:border-[#E85D2A]'
                  }`}
                >
                  {st.label}
                </button>
              ))}
            </div>

            {/* Step 1: Upload */}
            {bulkStep === 'upload' && (
              <Card className="p-8 text-center border-dashed border-2 border-[#D8D1C7] space-y-3">
                <Upload className="w-8 h-8 text-[#E85D2A] mx-auto" />
                <h2 className="text-base font-bold text-[#1E1B18]">Upload Shopify or Product Export CSV</h2>
                <p className="text-xs text-[#6B625A]">Supports UTF-8, UTF-8-BOM, comma/semicolon/tab delimiters. Current file: <span className="font-mono font-semibold">{bulkFileName}</span></p>
                <label className="inline-flex items-center gap-2 px-4 py-2 rounded-lg bg-[#E85D2A] text-white text-sm font-medium cursor-pointer hover:bg-[#D14E1F]">
                  <span>Choose CSV File</span>
                  <input type="file" accept=".csv,text/csv" className="hidden" onChange={(e) => handleBulkCsvUpload(e.target.files?.[0])} />
                </label>
              </Card>
            )}

            {/* Step 2: Column Mapping */}
            {bulkStep === 'map' && (
              <Card className="p-5 space-y-4">
                <div className="flex items-center justify-between">
                  <h2 className="text-sm font-bold text-[#1E1B18]">Auto-Detected Column Mapping</h2>
                  <span className="text-xs font-mono text-[#6B625A]">Delimiter: {bulkDelimiter === '\t' ? 'TAB' : bulkDelimiter}</span>
                </div>
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 text-xs">
                  {Object.entries(bulkMapping).map(([field, col]) => (
                    <div key={field}>
                      <label className="block font-semibold text-[#4A433D] uppercase mb-1">{field} {field === 'title' ? '*' : ''}</label>
                      <select
                        value={col}
                        onChange={(e) => setBulkMapping((m) => ({ ...m, [field]: e.target.value }))}
                        className="w-full rounded-lg border border-[#D8D1C7] px-2.5 py-2 bg-white"
                      >
                        <option value="">(Skip)</option>
                        {bulkRawHeaders.map((h) => <option key={h} value={h}>{h}</option>)}
                      </select>
                    </div>
                  ))}
                </div>
                <Button size="sm" onClick={() => setBulkStep('options')}>Continue to Run Options</Button>
              </Card>
            )}

            {/* Step 3: Run Options */}
            {bulkStep === 'options' && (
              <Card className="p-5 space-y-4">
                <h2 className="text-sm font-bold text-[#1E1B18]">Classification Run Options</h2>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 text-xs">
                  <div>
                    <label className="block font-semibold text-[#4A433D] mb-1">Default Origin Country</label>
                    <select value={bulkOptions.defaultOrigin} onChange={(e) => setBulkOptions((o) => ({ ...o, defaultOrigin: e.target.value }))} className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 bg-white">
                      {COUNTRIES.slice(0, 6).map((c) => <option key={c.code} value={c.code}>{c.name} ({c.code})</option>)}
                    </select>
                  </div>
                  <div>
                    <label className="block font-semibold text-[#4A433D] mb-1">Review Confidence Threshold: {(bulkOptions.threshold * 100).toFixed(0)}%</label>
                    <input type="range" min="0.5" max="0.95" step="0.05" value={bulkOptions.threshold} onChange={(e) => setBulkOptions((o) => ({ ...o, threshold: parseFloat(e.target.value) }))} className="w-full accent-[#E85D2A]" />
                  </div>
                </div>
                <Button size="sm" onClick={runBulkBatch} disabled={bulkRunning || !bulkRows.length}>
                  {bulkRunning ? `Classifying (${bulkProgress}%)…` : 'Run Classification'}
                </Button>
              </Card>
            )}

            {bulkProgress > 0 && (
              <div className="w-full bg-[#E5E0D8] h-2.5 rounded-full overflow-hidden">
                <div className="bg-[#E85D2A] h-full transition-all duration-300" style={{ width: `${bulkProgress}%` }} />
              </div>
            )}

            {/* Step 4 & 5: Review Table + Summary Bar + Export */}
            {(bulkStep === 'review' || bulkStep === 'download') && (
              <>
                <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs">
                  <Card className="p-3"><span className="text-[#6B625A] block">Total Rows</span><span className="font-mono text-lg font-bold">{bulkRows.length}</span></Card>
                  <Card className="p-3"><span className="text-[#6B625A] block">Accepted / Auto</span><span className="font-mono text-lg font-bold text-[#15803D]">{bulkRows.filter((r) => r.status === 'Auto-accepted' || r.status === 'Accepted' || r.status === 'Edited').length}</span></Card>
                  <Card className="p-3"><span className="text-[#6B625A] block">Needs Review / Answer</span><span className="font-mono text-lg font-bold text-[#D97706]">{bulkRows.filter((r) => r.status === 'Needs answer' || r.status === 'Needs review').length}</span></Card>
                  <Card className="p-3"><span className="text-[#6B625A] block">Resolved Results</span><span className="font-mono text-lg font-bold text-[#E85D2A]">{bulkRows.length ? Math.round((bulkRows.filter((r) => ['Auto-accepted', 'Accepted', 'Edited'].includes(r.status)).length / bulkRows.length) * 100) : 0}%</span></Card>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="flex flex-wrap gap-1.5">
                    {[
                      { id: 'all', label: 'All' },
                      { id: 'resolved', label: 'Accepted / Auto' },
                      { id: 'needs', label: 'Needs Answer' },
                      { id: 'high', label: 'High Duty / Sec. 301' },
                    ].map((f) => (
                      <button key={f.id} onClick={() => setBulkFilter(f.id)} className={`px-3 py-1 rounded-full text-xs font-medium border cursor-pointer ${bulkFilter === f.id ? 'bg-[#1E1B18] text-white border-[#1E1B18]' : 'bg-white text-[#4A433D] border-[#D8D1C7]'}`}>
                        {f.label}
                      </button>
                    ))}
                  </div>
                  <div className="flex flex-wrap gap-2">
                    <Button size="sm" variant="subtle" onClick={handleBulkAcceptAboveThreshold}>
                      Accept ≥ {(bulkOptions.threshold * 100).toFixed(0)}%
                    </Button>
                    <Button size="sm" variant="subtle" onClick={() => {
                      bulkRows.filter((r) => ['Auto-accepted', 'Accepted', 'Edited'].includes(r.status)).forEach((r) => handleSaveToLibrary({
                        rawTitle: r.title,
                        origin: r.origin,
                        destination: r.dest,
                        confidence: r.confidence,
                        status: r.status,
                        classification: r.classification,
                      }, r.sku));
                    }}>
                      Watch Accepted SKUs
                    </Button>
                    <Button size="sm" variant="secondary" onClick={() => {
                      const unresolved = bulkRows.filter((r) => r.status === 'Needs answer' || r.status === 'Needs review').length;
                      if (unresolved > 0) showToast(`Note: Exporting ${unresolved} unresolved row(s) marked as unresolved.`);
                      downloadCsv('customs-ready-export.csv', ['SKU', 'Handle', 'Original Title', 'Customs Description', 'HS6', 'Destination Code', 'Destination', 'Confidence', 'Status', 'Duty Rate %', 'Flags', 'Top Ruling'], bulkRows.map((r) => [r.sku, r.handle || '', r.title, r.customsDesc || r.title, r.hs6 || '', r.code, r.dest || 'US', (r.confidence * 100).toFixed(0) + '%', r.status, r.dutyPct, (r.flags || []).join('; '), r.ruling || '']));
                    }}>
                      <Download className="w-3.5 h-3.5" /> Customs-Ready CSV
                    </Button>
                  </div>
                </div>
                <p className="text-[11px] text-[#6B625A]">Accept actions are local review markers only; classifications and watchlist entries are stored separately by the backend.</p>

                <Card className="overflow-x-auto">
                  <table className="w-full text-sm text-left">
                    <thead className="bg-[#FAF8F5] border-b border-[#E5E0D8] text-xs uppercase text-[#6B625A]">
                      <tr><th className="p-3.5">SKU</th><th className="p-3.5">Product & Customs Desc</th><th className="p-3.5">HS Code</th><th className="p-3.5">Origin</th><th className="p-3.5">Duty %</th><th className="p-3.5">Status</th><th className="p-3.5">Actions</th></tr>
                    </thead>
                    <tbody className="divide-y divide-[#E5E0D8]">
                      {filteredBulk.map((r) => (
                        <tr key={r.id || r.sku}>
                          <td className="p-3.5 font-mono text-xs">{r.sku}</td>
                          <td className="p-3.5">
                            <div className="font-medium text-[#1E1B18]">{r.title}</div>
                            <div className="text-[11px] text-[#6B625A] line-clamp-1">{r.customsDesc}</div>
                          </td>
                          <td className="p-3.5 font-mono font-bold">{r.code}</td>
                          <td className="p-3.5 font-mono">{r.origin}</td>
                          <td className="p-3.5 font-mono">{r.dutyPct == null ? '—' : `${r.dutyPct}%`}</td>
                          <td className="p-3.5">
                            <StatusBadge variant={r.status === 'Auto-accepted' || r.status === 'Accepted' || r.status === 'Edited' ? 'emerald' : 'amber'}>
                              {r.status} ({(r.confidence * 100).toFixed(0)}%)
                            </StatusBadge>
                          </td>
                          <td className="p-3.5 flex gap-1.5">
                            <Button size="sm" variant="subtle" onClick={() => setBulkDrawerRow(r)}>Inspect</Button>
                            {(r.status === 'Needs review' || r.status === 'Needs answer') && (
                              <Button size="sm" variant="secondary" onClick={() => handleBulkAccept(r.id)}>Accept</Button>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </Card>
              </>
            )}

            {/* Inline Row Review Drawer */}
            {bulkDrawerRow && (
              <div className="fixed inset-0 z-50 bg-black/40 flex justify-end">
                <div className="bg-white w-full max-w-md h-full p-6 shadow-2xl overflow-y-auto space-y-4">
                  <div className="flex justify-between items-center border-b border-[#E5E0D8] pb-3">
                    <div>
                      <h3 className="font-bold text-[#1E1B18]">{bulkDrawerRow.title}</h3>
                      <p className="font-mono text-xs text-[#6B625A]">{bulkDrawerRow.sku} • {bulkDrawerRow.code}</p>
                    </div>
                    <button onClick={() => setBulkDrawerRow(null)} className="p-1 text-[#6B625A] hover:text-[#1E1B18]"><X className="w-5 h-5" /></button>
                  </div>
                  <div className="p-3 rounded-lg bg-[#FAF8F5] border border-[#E5E0D8] text-xs space-y-1">
                    <div className="font-semibold text-[#1E1B18]">Customs Description:</div>
                    <p className="text-[#4A433D]">{bulkDrawerRow.customsDesc}</p>
                    <div className="text-[#6B625A] pt-1">Ruling: <span className="font-mono">{bulkDrawerRow.ruling}</span></div>
                    {bulkDrawerRow.error && <p role="alert" className="text-red-700 pt-1">{bulkDrawerRow.error}</p>}
                  </div>
                  {bulkDrawerRow.clarifyingQuestion && (
                    <div className="p-3.5 rounded-lg bg-[#FFFBEB] border border-[#F59E0B] space-y-2 text-xs">
                      <div className="font-bold text-[#92400E]">Clarifying Question</div>
                      <p className="text-[#78350F]">{bulkDrawerRow.clarifyingQuestion}</p>
                      <input
                        value={bulkClarificationAnswer}
                        onChange={(event) => setBulkClarificationAnswer(event.target.value)}
                        placeholder="Enter the answer supplied for this product"
                        className="w-full rounded-lg border border-[#FCD34D] bg-white px-3 py-2 text-sm"
                      />
                      <Button size="sm" variant="primary" onClick={() => handleBulkClarify(bulkDrawerRow.id, bulkClarificationAnswer)} disabled={!bulkClarificationAnswer.trim()}>
                        Submit answer to backend
                      </Button>
                    </div>
                  )}
                  <Button variant="dark" className="w-full" onClick={() => setBulkDrawerRow(null)}>Close Drawer</Button>
                </div>
              </div>
            )}
          </div>
        )}

        {/* D. WORKSPACE: PARTS LIBRARY & COMPLIANCE RADAR (/app/radar) */}
        {route === 'radar' && (
          <div className="max-w-7xl mx-auto px-4 sm:px-6 py-8 space-y-6">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <div className="flex items-center gap-2">
                  <h1 className="text-2xl font-bold text-[#1E1B18]">SKU Watchlist & Compliance Radar</h1>
                  <StatusBadge variant={tariffChangeFeed?.data_gap ? 'amber' : 'emerald'}>
                    {tariffChangeFeed?.data_gap ? 'Change history unavailable' : 'Live feed'}
                  </StatusBadge>
                </div>
                <p className="text-xs text-[#6B625A]">
                  Dataset {apiStatus?.dataset_revision || 'unknown'} · Last sync {apiStatus?.sync_timestamp || 'not reported'}
                </p>
              </div>
              <Button size="sm" variant="primary" onClick={refreshRadar} disabled={radarLoading}>
                <RefreshCw className={`w-3.5 h-3.5 ${radarLoading ? 'animate-spin' : ''}`} /> Refresh feed
              </Button>
            </div>

            {/* KPI Cards */}
            <div className="grid grid-cols-2 md:grid-cols-4 gap-3 text-xs">
              <Card className="p-4"><span className="text-[#6B625A] block">Watched SKUs</span><span className="font-mono text-2xl font-bold text-[#1E1B18]">{partsLibrary.length}</span></Card>
              <Card className="p-4"><span className="text-[#6B625A] block">Reported Changes</span><span className="font-mono text-2xl font-bold text-[#E85D2A]">{tariffChangeFeed?.items?.length || 0}</span></Card>
              <Card className="p-4"><span className="text-[#6B625A] block">Rate Changed SKUs</span><span className="font-mono text-2xl font-bold text-[#D97706]">{partsLibrary.filter((s) => s.status === 'Rate Changed').length}</span></Card>
              <Card className="p-4"><span className="text-[#6B625A] block">Loaded Jurisdictions</span><span className="font-mono text-sm font-bold">{Object.entries(apiStatus?.loaded_jurisdictions || {}).filter(([, loaded]) => loaded).map(([code]) => code).join(', ') || 'None'}</span></Card>
            </div>

            {/* Jurisdiction Filter + Honest Data Gap Notice */}
            <div className="flex flex-wrap items-center gap-2">
              {['ALL', 'US', 'UK', 'EU'].map((j) => (
                <button key={j} onClick={() => setRadarJurisdiction(j)} className={`px-3 py-1 rounded-full text-xs font-semibold border cursor-pointer ${radarJurisdiction === j ? 'bg-[#1E1B18] text-white border-[#1E1B18]' : 'bg-white text-[#4A433D] border-[#D8D1C7]'}`}>
                  {j}
                </button>
              ))}
            </div>

            {tariffChangeFeed?.data_gap && (
              <Card className="p-4 bg-[#FFFBEB] border-[#F59E0B] text-xs text-[#92400E] flex items-center gap-2">
                <AlertTriangle className="w-4 h-4 shrink-0" />
                <span>{tariffChangeFeed.message} No rates or change events are inferred.</span>
              </Card>
            )}

            <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
              {(tariffChangeFeed?.items || []).map((change, index) => (
                <Card key={change.id || `${change.code || change.hts_code || index}`} className="p-4 space-y-2 border-l-4 border-l-[#E85D2A]">
                  <div className="flex justify-between items-center">
                    <span className="font-mono font-bold text-sm text-[#1E1B18]">{change.code || change.hts_code || 'Tariff update'}</span>
                    <StatusBadge variant="amber">{change.change_type || 'Changed'}</StatusBadge>
                  </div>
                  <p className="text-xs text-[#4A433D]">{change.description || change.note || 'Change details returned by the backend.'}</p>
                  <p className="text-[11px] text-[#6B625A] font-mono">Effective: {change.effective_date || 'Not specified'}</p>
                </Card>
              ))}
            </div>

            <Card className="overflow-x-auto">
              <table className="w-full text-sm text-left">
                <thead className="bg-[#FAF8F5] border-b border-[#E5E0D8] text-xs uppercase text-[#6B625A]">
                  <tr><th className="p-3.5">SKU</th><th className="p-3.5">Product</th><th className="p-3.5">Verified Code</th><th className="p-3.5">Origin</th><th className="p-3.5">Duty %</th><th className="p-3.5">Status</th><th className="p-3.5">Audit</th></tr>
                </thead>
                <tbody className="divide-y divide-[#E5E0D8]">
                  {partsLibrary.map((s) => (
                    <tr key={s.id}>
                      <td className="p-3.5 font-mono text-xs">{s.sku}</td>
                      <td className="p-3.5 font-medium">{s.title}</td>
                      <td className="p-3.5 font-mono font-bold">{s.code}</td>
                      <td className="p-3.5 font-mono">{s.origin}</td>
                      <td className="p-3.5 font-mono">{s.dutyPct == null ? '—' : `${s.dutyPct}%`}</td>
                      <td className="p-3.5">
                        <StatusBadge variant={s.status === 'Verified' ? 'emerald' : s.status === 'Rate Changed' ? 'terracotta' : 'amber'}>{s.status}</StatusBadge>
                      </td>
                      <td className="p-3.5">
                        <div className="flex gap-1">
                          <Button size="sm" variant="subtle" onClick={() => setDrawerSku(s)}><History className="w-3.5 h-3.5" /> Trail</Button>
                          <Button size="sm" variant="danger" onClick={() => deleteWatchlistItem(s.sku)} aria-label={`Remove ${s.sku}`}>
                            <Trash2 className="w-3.5 h-3.5" />
                          </Button>
                        </div>
                      </td>
                    </tr>
                  ))}
                  {!partsLibrary.length && (
                    <tr><td className="p-5 text-sm text-[#6B625A]" colSpan="7">No saved products for this API key. Save a completed classification to build the watchlist.</td></tr>
                  )}
                </tbody>
              </table>
            </Card>
          </div>
        )}

        {/* PRO FEATURE: CLASSIFICATION HISTORY */}
        {route === 'history' && (
          <div className="max-w-7xl mx-auto px-4 sm:px-6 py-8 space-y-5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h1 className="text-2xl font-bold text-[#1E1B18]">Classification History</h1>
                <p className="text-xs text-[#6B625A]">Browser-local history stored in this browser; it is not synced to the backend or other devices.</p>
              </div>
              <Button size="sm" variant="primary" onClick={() => setRoute('classify')}>
                <Plus className="w-3.5 h-3.5" /> New Classification
              </Button>
            </div>
            <Card className="overflow-x-auto">
              <table className="w-full text-sm text-left">
                <thead className="bg-[#FAF8F5] border-b border-[#E5E0D8] text-xs uppercase text-[#6B625A]">
                  <tr><th className="p-3.5">Date</th><th className="p-3.5">Product</th><th className="p-3.5">HS Code</th><th className="p-3.5">Route</th><th className="p-3.5">Duty %</th><th className="p-3.5">Status</th><th className="p-3.5">Action</th></tr>
                </thead>
                <tbody className="divide-y divide-[#E5E0D8]">
                  {classificationHistory.map((h) => (
                    <tr key={h.id}>
                      <td className="p-3.5 font-mono text-xs text-[#6B625A]">{h.timestamp}</td>
                      <td className="p-3.5 font-medium text-[#1E1B18]">{h.rawTitle}</td>
                      <td className="p-3.5 font-mono font-bold">{h.code}</td>
                      <td className="p-3.5 font-mono text-xs">{h.origin} → {h.destination}</td>
                      <td className="p-3.5 font-mono">{h.totalDutyPct == null ? '—' : `${h.totalDutyPct}%`}</td>
                      <td className="p-3.5"><StatusBadge variant={h.status === 'Resolved' ? 'emerald' : 'amber'}>{h.status}</StatusBadge></td>
                      <td className="p-3.5">
                        <Button size="sm" variant="secondary" onClick={() => {
                          setClsForm((f) => ({ ...f, title: h.rawTitle, origin: h.origin, destination: h.destination }));
                          setClsResult(null);
                          setRoute('classify');
                        }}>
                          Reuse
                        </Button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </Card>
          </div>
        )}

        {/* HOW IT WORKS */}
        {route === 'how-it-works' && (
          <div className="max-w-5xl mx-auto px-4 sm:px-6 py-10 space-y-6">
            <h1 className="text-3xl font-bold text-[#1E1B18]">How It Works</h1>
            <p className="text-sm text-[#4A433D]">Submit product details, review the backend response and data coverage, then verify the result with official sources before customs entry.</p>
            <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
              {[
                { step: '1', title: 'Describe Your Product', desc: 'Type or paste a product title, material, and origin country in plain English.' },
                { step: '2', title: 'Review the Response', desc: 'Inspect the available GRI steps, confidence, clarification prompts, and data warnings.' },
                { step: '3', title: 'Export & Monitor', desc: 'Export local CSV results and save products to your API-key-scoped watchlist. Change alerts require historical data.' },
              ].map((s) => (
                <Card key={s.step} className="p-6 space-y-2">
                  <div className="w-8 h-8 rounded-full bg-[#E85D2A] text-white font-mono font-bold flex items-center justify-center text-sm">{s.step}</div>
                  <h3 className="font-bold text-[#1E1B18]">{s.title}</h3>
                  <p className="text-xs text-[#6B625A]">{s.desc}</p>
                </Card>
              ))}
            </div>
            <Button onClick={() => setRoute('classify')}>Try the Classifier</Button>
          </div>
        )}

        {/* INDUSTRIES DETAIL VIEW */}
        {route === 'industry' && (
          <div className="max-w-5xl mx-auto px-4 sm:px-6 py-10 space-y-6">
            <StatusBadge variant="terracotta">Industry Solution</StatusBadge>
            <h1 className="text-3xl font-bold text-[#1E1B18]">{activeSubPage}</h1>
            <p className="text-sm text-[#4A433D] max-w-2xl">
              TariffFlow's MVP can submit product details for backend classification and US duty estimates where the configured data supports them. Results require review and are not binding customs advice.
            </p>
            <ConnectApiBanner
              title={`Classify your ${activeSubPage} catalog`}
              onConfigure={() => setRoute('developers')}
            />
          </div>
        )}

        {/* CASE STUDIES */}
        {route === 'case-studies' && (
          <div className="max-w-5xl mx-auto px-4 sm:px-6 py-10 space-y-6">
            <h1 className="text-3xl font-bold text-[#1E1B18]">Case Studies</h1>
            <Card className="p-6 text-sm text-[#6B625A]">No verified customer case studies are included in this MVP.</Card>
          </div>
        )}

        {/* RESOURCES DETAIL VIEW */}
        {route === 'resource' && (
          <div className="max-w-5xl mx-auto px-4 sm:px-6 py-10 space-y-4">
            <StatusBadge variant="neutral">Resources</StatusBadge>
            <h1 className="text-3xl font-bold text-[#1E1B18]">{activeSubPage}</h1>
            <p className="text-sm text-[#4A433D]">Practical articles, step-by-step customs guides, and live workshops for SMB e-commerce brands and logistics teams.</p>
          </div>
        )}

        {/* ABOUT US DETAIL VIEW */}
        {route === 'about' && (
          <div className="max-w-5xl mx-auto px-4 sm:px-6 py-10 space-y-4">
            <StatusBadge variant="neutral">About Us</StatusBadge>
            <h1 className="text-3xl font-bold text-[#1E1B18]">{activeSubPage}</h1>
            <p className="text-sm text-[#4A433D]">
              {activeSubPage === 'Contact us'
                ? 'Reach our trade-compliance support team at support@tariffflow.io for onboarding, custom catalog reviews, or enterprise inquiries.'
                : 'TariffFlow builds transparent, audit-defensible HS classification and duty intelligence software for modern cross-border commerce.'}
            </p>
          </div>
        )}

        {/* E. WORKSPACE: DEVELOPERS, WEBHOOKS & MCP HUB (/app/developers) */}
        {route === 'developers' && (
          <div className="max-w-7xl mx-auto px-4 sm:px-6 py-8 space-y-6">
            <h1 className="text-2xl font-bold text-[#1E1B18]">Developers, Webhooks & Automation Hub</h1>
            <p className="text-xs text-[#6B625A]">This MVP stores the API key in this browser's localStorage. Create keys locally with the backend CLI; no key-management HTTP endpoint is available.</p>

            <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
              {/* Backend usage */}
              <Card className="p-5 space-y-3">
                <div className="flex justify-between items-center">
                  <h2 className="text-sm font-bold uppercase tracking-wide text-[#1E1B18]">Quota & Usage (/v1/usage)</h2>
                  <StatusBadge variant={usage ? 'emerald' : 'amber'}>{usage?.tier || 'No key loaded'}</StatusBadge>
                </div>
                <div className="font-mono text-2xl font-bold">
                  {usage?.requests_consumed ?? '—'} <span className="text-sm font-normal text-[#6B625A]">/ {usage?.monthly_quota ?? '—'} requests</span>
                </div>
                <div className="w-full h-3 rounded-full bg-[#F0ECE6] overflow-hidden">
                  <div className="bg-[#E85D2A] h-full" style={{ width: `${usage?.monthly_quota ? Math.min(100, (usage.requests_consumed / usage.monthly_quota) * 100) : 0}%` }} />
                </div>
                <p className="text-xs text-[#6B625A]">Resets on: {usage?.resets_on || '—'} · Remaining: {usage?.requests_remaining ?? '—'}</p>
              </Card>

              {/* API key input */}
              <Card className="p-5 space-y-3">
                <h2 className="text-sm font-bold uppercase tracking-wide text-[#1E1B18]">Backend API Key</h2>
                <input
                  type="password"
                  value={apiKey}
                  onChange={(event) => setApiKey(event.target.value)}
                  placeholder="Paste a key created by scripts.create_key"
                  autoComplete="new-password"
                  className="w-full rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm font-mono"
                />
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <code className="text-xs text-[#6B625A]">python -m scripts.create_key --owner local --tier pro</code>
                  <Button size="sm" variant="secondary" onClick={() => setApiKey('')} disabled={!apiKey}>Clear key</Button>
                </div>
                {workspaceError && <p role="alert" className="text-xs text-[#B45309]">{workspaceError}</p>}
              </Card>
            </div>

            {/* Webhook Subscription Form */}
            <Card className="p-5 space-y-3">
              <h2 className="text-sm font-bold uppercase tracking-wide text-[#1E1B18]">Webhook Alerts (/v1/webhooks/subscribe)</h2>
              <div className="flex flex-col sm:flex-row gap-2">
                <input value={newWebhookUrl} onChange={(e) => setNewWebhookUrl(e.target.value)} placeholder="https://hooks.slack.com/... or n8n webhook URL" className="flex-1 rounded-lg border border-[#D8D1C7] px-3 py-2 text-sm font-mono" />
                <Button onClick={subscribeWebhook} disabled={webhookLoading || !newWebhookUrl.trim()}>
                  {webhookLoading ? 'Saving…' : 'Subscribe'}
                </Button>
              </div>
              <p className="text-xs text-[#6B625A]">Subscriptions are persisted, but delivery is inactive until a tariff-change event source is loaded.</p>
              <div className="space-y-2">
                {webhooks.map((w) => (
                  <div key={w.id} className="p-2.5 rounded-lg bg-[#FAF8F5] border border-[#E5E0D8] flex justify-between items-center text-xs">
                    <span className="font-mono">{w.url}</span>
                    <StatusBadge variant={w.active ? 'emerald' : 'amber'}>{Array.isArray(w.events) ? w.events.join(', ') : w.events}</StatusBadge>
                  </div>
                ))}
              </div>
            </Card>

            {/* Claude / Cursor MCP Config & n8n JSON */}
            <div className="grid grid-cols-1 lg:grid-cols-2 gap-5">
              <Card className="p-5 bg-[#1E1B18] text-[#FAF8F5] space-y-3">
                <div className="flex justify-between items-center">
                  <h3 className="text-sm font-bold">Claude Desktop / Cursor MCP Config</h3>
                  <Button size="sm" variant="primary" onClick={() => handleCopy(JSON.stringify({ mcpServers: { tariffflow: { command: 'npx', args: ['-y', '@tariffflow/mcp-server'], env: { TARIFFFLOW_API_KEY: 'YOUR_API_KEY' } } } }, null, 2), 'MCP template copied; replace YOUR_API_KEY securely.')}>
                    <Copy className="w-3.5 h-3.5" /> Copy JSON
                  </Button>
                </div>
                <pre className="text-xs font-mono text-[#E5E0D8] overflow-x-auto">{`{
  "mcpServers": {
    "tariffflow": {
      "command": "npx",
      "args": ["-y", "@tariffflow/mcp-server"],
      "env": {
        "TARIFFFLOW_API_KEY": "YOUR_API_KEY"
      }
    }
  }
}`}</pre>
              </Card>
              <Card className="p-5 space-y-3 flex flex-col justify-between">
                <div>
                  <h3 className="text-sm font-bold text-[#1E1B18]">n8n / Make HTTP Node Template</h3>
                  <p className="text-xs text-[#6B625A] mt-1">Pre-configured node targeting <span className="font-mono">{API_CONFIG.BASE_URL}/v1/classify</span>.</p>
                </div>
                <Button variant="secondary" onClick={() => downloadJson('tariffflow-n8n-node.json', { name: 'TariffFlow Classify', method: 'POST', url: `${API_CONFIG.BASE_URL}/v1/classify` })}>
                  <Download className="w-4 h-4" /> Download n8n JSON Template
                </Button>
              </Card>
            </div>
          </div>
        )}

        {/* PRESERVED FREE TRADE TOOLS VIEW */}
        {route === 'tools' && (
          <div className="max-w-7xl mx-auto px-4 sm:px-6 py-8 space-y-6">
            <div>
              <h1 className="text-2xl font-bold text-[#1E1B18]">Free Trade Tools</h1>
              <p className="text-xs text-[#6B625A] mt-1">Client-side tools are available without an account. Live classification, watchlists, usage and webhooks require a backend API key.</p>
            </div>

            <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-2.5">
              {FREE_TOOLS_LIST.map((t) => {
                const isSelected = activeTool === t.id;
                return (
                  <button
                    key={t.id}
                    onClick={() => openTool(t.id)}
                    className={`text-left p-3 rounded-xl border transition-colors cursor-pointer ${
                      isSelected ? 'bg-[#1E1B18] text-white border-[#1E1B18]' : 'bg-white text-[#1E1B18] border-[#E5E0D8] hover:border-[#E85D2A]'
                    }`}
                  >
                    <t.icon className={`w-4 h-4 mb-1.5 ${isSelected ? 'text-[#E85D2A]' : 'text-[#E85D2A]'}`} />
                    <div className="text-xs font-semibold leading-tight">{t.name}</div>
                  </button>
                );
              })}
            </div>
            <div className="pt-2 space-y-6">
              {activeTool === 'us-hts-lookup' && <HtsLookupTool onToast={showToast} />}
              {activeTool === 'duty-calculator' && <DutyCalculatorTool onToast={showToast} />}
              {activeTool === 'landed-cost' && <LandedCostTool onToast={showToast} />}
              {activeTool === 'validator' && <HsValidatorTool onToast={showToast} />}
              {activeTool === 'invoice' && <CommercialInvoiceTool onToast={showToast} />}
              {activeTool === 'comparison' && <CountryComparisonTool apiKey={apiKey} onToast={showToast} />}
              {activeTool === 'shopify' && <ShopifyCheckerTool onToast={showToast} />}
              <ConnectApiBanner
                title="Configure your backend connection"
                subtitle="Use the local API key for classification, watchlist storage, usage and webhook subscriptions."
                onConfigure={() => setRoute('developers')}
              />
            </div>
          </div>
        )}

        {/* PRICING PAGE */}
        {route === 'pricing' && (
          <div className="max-w-7xl mx-auto px-4 sm:px-6 py-10 space-y-6">
            <h1 className="text-3xl font-bold text-[#1E1B18]">Plan & Billing</h1>
            <Card className="p-6 space-y-3">
              <StatusBadge variant="amber">Billing is not integrated in this MVP</StatusBadge>
              <p className="text-sm text-[#4A433D]">
                Plan changes cannot be purchased from this app. The backend reports the active API tier and usage quota after you add a key.
              </p>
              <p className="text-xs text-[#6B625A]">Current API tier: <strong>{usage?.tier || 'not loaded'}</strong></p>
              <Button className="w-fit" onClick={() => setRoute('developers')}>Configure API key</Button>
            </Card>
          </div>
        )}
      </main>

      {/* Audit Trail Drawer */}
      {drawerSku && (
        <div className="fixed inset-0 z-50 bg-black/40 flex justify-end">
          <div className="bg-white w-full max-w-md h-full p-6 shadow-2xl flex flex-col justify-between">
            <div>
              <div className="flex justify-between items-center border-b border-[#E5E0D8] pb-3 mb-4">
                <div>
                  <h3 className="font-bold text-[#1E1B18]">Immutable Audit Trail</h3>
                  <p className="font-mono text-xs text-[#6B625A]">{drawerSku.sku} • {drawerSku.code}</p>
                </div>
                <button onClick={() => setDrawerSku(null)} className="p-1 text-[#6B625A] hover:text-[#1E1B18]"><X className="w-5 h-5" /></button>
              </div>
              <div className="space-y-2">
                {drawerSku.audit.map((line, i) => (
                  <div key={i} className="p-3 rounded-lg bg-[#FAF8F5] border border-[#E5E0D8] text-xs font-mono text-[#1E1B18]">{line}</div>
                ))}
              </div>
            </div>
            <Button variant="dark" onClick={() => setDrawerSku(null)}>Close Drawer</Button>
          </div>
        </div>
      )}

      {/* Footer */}
      <footer className="bg-white border-t border-[#E5E0D8] py-8 px-4 sm:px-6 mt-12">
        <div className="max-w-7xl mx-auto flex flex-col sm:flex-row justify-between items-start sm:items-center gap-4 text-xs text-[#6B625A]">
          <div>
            <span className="font-bold text-[#1E1B18]">TariffFlow</span> — Trade compliance workspace with transparent data coverage. Informational guidance only — not legal advice; verify binding rulings for formal customs entry.
          </div>
          <div className="flex gap-4">
            <button onClick={() => setRoute('classify')} className="hover:text-[#1E1B18]">Classify</button>
            <button onClick={() => setRoute('radar')} className="hover:text-[#1E1B18]">Radar</button>
            <button onClick={() => setRoute('developers')} className="hover:text-[#1E1B18]">Developers & MCP</button>
            <button onClick={() => setRoute('pricing')} className="hover:text-[#1E1B18]">Pricing</button>
          </div>
        </div>
      </footer>

      <Toast message={toast} onClose={() => setToast('')} />
    </div>
  );
}