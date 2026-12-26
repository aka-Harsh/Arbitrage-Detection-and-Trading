import { parseScaledDecimal } from './decimal';

export interface FormatDecimalOptions {
  minDecimals?: number;
  maxDecimals?: number;
  signed?: boolean;
  trimTrailingZeros?: boolean;
}

function addThousandsSeparators(intDigits: string): string {
  return intDigits.replace(/\B(?=(\d{3})+(?!\d))/g, ',');
}

function roundScaledToDecimals(
  scaled: bigint,
  scale: number,
  targetDecimals: number,
): { neg: boolean; intPart: string; fracPart: string } {
  const neg = scaled < 0n;
  let abs = neg ? -scaled : scaled;

  if (scale > targetDecimals) {
    const drop = scale - targetDecimals;
    const divisor = 10n ** BigInt(drop);
    const quotient = abs / divisor;
    const remainder = abs % divisor;
    const half = divisor / 2n;
    abs = remainder >= half ? quotient + 1n : quotient;
  } else if (scale < targetDecimals) {
    abs *= 10n ** BigInt(targetDecimals - scale);
  }

  if (abs === 0n) {
    return {
      neg: false,
      intPart: '0',
      fracPart: targetDecimals > 0 ? '0'.repeat(targetDecimals) : '',
    };
  }

  const raw = abs.toString();
  if (targetDecimals === 0) {
    return { neg, intPart: raw, fracPart: '' };
  }
  const padded = raw.padStart(targetDecimals + 1, '0');
  const splitIdx = padded.length - targetDecimals;
  return {
    neg,
    intPart: padded.slice(0, splitIdx),
    fracPart: padded.slice(splitIdx),
  };
}

export function formatDecimal(
  value: string | null | undefined,
  options: FormatDecimalOptions = {},
): string {
  const parsed = parseScaledDecimal(value);
  if (!parsed) {
    return '—';
  }

  const minDecimals = options.minDecimals ?? 0;
  const maxDecimals = Math.max(minDecimals, options.maxDecimals ?? parsed.scale);
  const effectiveScale = Math.min(Math.max(parsed.scale, minDecimals), maxDecimals);

  const { neg, intPart, fracPart } = roundScaledToDecimals(
    parsed.scaled,
    parsed.scale,
    effectiveScale,
  );

  let finalFrac = fracPart;
  if (options.trimTrailingZeros && finalFrac.length > minDecimals) {
    const minPart = finalFrac.slice(0, minDecimals);
    const extraPart = finalFrac.slice(minDecimals).replace(/0+$/, '');
    finalFrac = `${minPart}${extraPart}`;
  }

  const isZero = intPart === '0' && /^0*$/.test(finalFrac);
  const sign = neg && !isZero ? '-' : options.signed && !isZero ? '+' : '';
  const intFormatted = addThousandsSeparators(intPart);

  return finalFrac.length > 0
    ? `${sign}${intFormatted}.${finalFrac}`
    : `${sign}${intFormatted}`;
}

const CURRENCY_PREFIX: Record<string, string> = {
  USD: '$',
  EUR: '€',
  GBP: '£',
};

export function formatMoney(
  value: string | null | undefined,
  ccy = 'USD',
  options: { minDecimals?: number; maxDecimals?: number; signed?: boolean } = {},
): string {
  const parsed = parseScaledDecimal(value);
  if (!parsed) {
    return '—';
  }
  const minDecimals = options.minDecimals ?? 2;
  const maxDecimals = options.maxDecimals ?? 2;
  const formatted = formatDecimal(value, {
    minDecimals,
    maxDecimals,
    signed: false,
  });
  const isNeg = formatted.startsWith('-');
  const unsigned = isNeg ? formatted.slice(1) : formatted;
  const isZero = parsed.scaled === 0n;
  const sign = isNeg ? '-' : options.signed && !isZero ? '+' : '';

  const prefix = CURRENCY_PREFIX[ccy.toUpperCase()];
  if (prefix) {
    return `${sign}${prefix}${unsigned}`;
  }
  return `${sign}${unsigned} ${ccy}`;
}

export function formatPrice(
  value: string | null | undefined,
  ccy?: string,
): string {
  const parsed = parseScaledDecimal(value);
  if (!parsed) {
    return '—';
  }
  const maxDecimals = parsed.scale > 2 ? Math.min(parsed.scale, 6) : 2;
  const formatted = formatDecimal(value, {
    minDecimals: 2,
    maxDecimals,
    trimTrailingZeros: maxDecimals > 2,
  });
  if (!ccy) return formatted;
  const prefix = CURRENCY_PREFIX[ccy.toUpperCase()];
  return prefix ? `${prefix}${formatted}` : `${formatted} ${ccy}`;
}

export function formatQty(value: string | null | undefined): string {
  return formatDecimal(value, {
    minDecimals: 0,
    maxDecimals: 6,
    trimTrailingZeros: true,
  });
}

export function formatBps(value: string | null | undefined): string {
  const formatted = formatDecimal(value, {
    minDecimals: 1,
    maxDecimals: 2,
    signed: true,
  });
  return formatted === '—' ? '—' : `${formatted} bps`;
}

export function formatSignedPctString(value: string | null | undefined): string {
  const formatted = formatDecimal(value, {
    minDecimals: 2,
    maxDecimals: 2,
    signed: true,
  });
  return formatted === '—' ? '—' : `${formatted}%`;
}

export function formatRatioPct(
  value: number | null | undefined,
  decimals = 1,
): string {
  if (value === null || value === undefined || Number.isNaN(value)) {
    return '—';
  }
  return `${(value * 100).toFixed(decimals)}%`;
}

export function formatAge(
  tsMs: number | null | undefined,
  nowMs: number = Date.now(),
): string {
  if (tsMs === null || tsMs === undefined) return '—';
  const diff = Math.max(0, nowMs - tsMs);
  return formatDurationMs(diff);
}

export function formatDurationMs(ms: number): string {
  if (ms < 1000) {
    return `${Math.round(ms)}ms`;
  }
  const totalSec = Math.floor(ms / 1000);
  if (totalSec < 60) {
    return `${totalSec}s`;
  }
  const min = Math.floor(totalSec / 60);
  const sec = totalSec % 60;
  if (min < 60) {
    return sec > 0 ? `${min}m ${sec}s` : `${min}m`;
  }
  const hrs = Math.floor(min / 60);
  const remMin = min % 60;
  if (hrs < 24) {
    return remMin > 0 ? `${hrs}h ${remMin}m` : `${hrs}h`;
  }
  const days = Math.floor(hrs / 24);
  const remHrs = hrs % 24;
  return remHrs > 0 ? `${days}d ${remHrs}h` : `${days}d`;
}

export function formatTimestamp(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return '—';
  return new Date(ms).toLocaleTimeString([], {
    hour12: false,
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

export function formatDateTime(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return '—';
  return new Date(ms).toLocaleString([], {
    month: 'short',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
    hour12: false,
  });
}

export function formatIntervalSeconds(seconds: number): string {
  if (seconds % 3600 === 0) {
    return `${seconds / 3600}h`;
  }
  if (seconds % 60 === 0) {
    return `${seconds / 60}m`;
  }
  return `${seconds}s`;
}
