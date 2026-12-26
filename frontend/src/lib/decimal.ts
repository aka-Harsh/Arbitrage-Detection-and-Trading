/**
 * Exact BigInt-backed decimal helpers.
 * All monetary and quantity calculations stay in exact decimal strings rather
 * than binary IEEE-754 floats. Float conversion is only exposed explicitly
 * for chart plotting and CSS percentage widths.
 */

export interface ScaledDecimal {
  scaled: bigint;
  scale: number;
}

const DECIMAL_RE = /^([+-])?(?:(\d+)(?:\.(\d*))?|\.(\d+))(?:[eE]([+-]?\d+))?$/;

export function parseScaledDecimal(
  input: string | null | undefined,
): ScaledDecimal | null {
  if (input === null || input === undefined) {
    return null;
  }
  const trimmed = input.trim();
  if (trimmed === '') {
    return null;
  }
  const match = DECIMAL_RE.exec(trimmed);
  if (!match) {
    return null;
  }

  const sign = match[1] === '-' ? -1n : 1n;
  const intPart = match[2] ?? '';
  const fracPart = match[3] ?? match[4] ?? '';
  const exp = match[5] ? Number.parseInt(match[5], 10) : 0;

  const combinedDigits = `${intPart}${fracPart}`.replace(/^0+(?=\d)/, '') || '0';
  let scale = fracPart.length - exp;
  let digits = BigInt(combinedDigits);

  if (scale < 0) {
    digits *= 10n ** BigInt(-scale);
    scale = 0;
  }

  if (digits === 0n) {
    return { scaled: 0n, scale: 0 };
  }

  return { scaled: sign * digits, scale };
}

export function scaledToString(value: ScaledDecimal): string {
  if (value.scaled === 0n) {
    return '0';
  }
  const neg = value.scaled < 0n;
  const absStr = (neg ? -value.scaled : value.scaled).toString();
  if (value.scale === 0) {
    return `${neg ? '-' : ''}${absStr}`;
  }
  const padded = absStr.padStart(value.scale + 1, '0');
  const splitIdx = padded.length - value.scale;
  const intPart = padded.slice(0, splitIdx);
  const fracPart = padded.slice(splitIdx).replace(/0+$/, '');
  if (fracPart.length === 0) {
    return `${neg ? '-' : ''}${intPart}`;
  }
  return `${neg ? '-' : ''}${intPart}.${fracPart}`;
}

function alignPair(
  a: ScaledDecimal,
  b: ScaledDecimal,
): { aVal: bigint; bVal: bigint; scale: number } {
  const scale = Math.max(a.scale, b.scale);
  const aVal = a.scaled * 10n ** BigInt(scale - a.scale);
  const bVal = b.scaled * 10n ** BigInt(scale - b.scale);
  return { aVal, bVal, scale };
}

export function compareDecimals(a: string, b: string): number {
  const pa = parseScaledDecimal(a) ?? { scaled: 0n, scale: 0 };
  const pb = parseScaledDecimal(b) ?? { scaled: 0n, scale: 0 };
  const { aVal, bVal } = alignPair(pa, pb);
  if (aVal < bVal) return -1;
  if (aVal > bVal) return 1;
  return 0;
}

export function addDecimals(a: string, b: string): string {
  const pa = parseScaledDecimal(a) ?? { scaled: 0n, scale: 0 };
  const pb = parseScaledDecimal(b) ?? { scaled: 0n, scale: 0 };
  const { aVal, bVal, scale } = alignPair(pa, pb);
  return scaledToString({ scaled: aVal + bVal, scale });
}

export function subDecimals(a: string, b: string): string {
  const pa = parseScaledDecimal(a) ?? { scaled: 0n, scale: 0 };
  const pb = parseScaledDecimal(b) ?? { scaled: 0n, scale: 0 };
  const { aVal, bVal, scale } = alignPair(pa, pb);
  return scaledToString({ scaled: aVal - bVal, scale });
}

export function sumDecimals(values: readonly string[]): string {
  let acc: ScaledDecimal = { scaled: 0n, scale: 0 };
  for (const item of values) {
    const parsed = parseScaledDecimal(item);
    if (!parsed) continue;
    const { aVal, bVal, scale } = alignPair(acc, parsed);
    acc = { scaled: aVal + bVal, scale };
  }
  return scaledToString(acc);
}

export function absDecimal(value: string): string {
  const parsed = parseScaledDecimal(value);
  if (!parsed) return '0';
  return scaledToString({
    scaled: parsed.scaled < 0n ? -parsed.scaled : parsed.scaled,
    scale: parsed.scale,
  });
}

export function isPositiveDecimal(value: string | null | undefined): boolean {
  const parsed = parseScaledDecimal(value);
  return parsed !== null && parsed.scaled > 0n;
}

export function isNegativeDecimal(value: string | null | undefined): boolean {
  const parsed = parseScaledDecimal(value);
  return parsed !== null && parsed.scaled < 0n;
}

export function isZeroDecimal(value: string | null | undefined): boolean {
  const parsed = parseScaledDecimal(value);
  return parsed === null || parsed.scaled === 0n;
}

/**
 * Exact ratio (numerator / denominator) * 100 using BigInt division,
 * returning a clamped number in [0, 100] strictly for visual progress bars.
 */
export function decimalRatioPct(numerator: string, denominator: string): number {
  const num = parseScaledDecimal(numerator);
  const den = parseScaledDecimal(denominator);
  if (!num || !den || den.scaled === 0n) {
    return 0;
  }
  const { aVal, bVal } = alignPair(num, den);
  const absNum = aVal < 0n ? -aVal : aVal;
  const absDen = bVal < 0n ? -bVal : bVal;
  if (absDen === 0n) return 0;
  const basisPoints = (absNum * 10000n) / absDen;
  const clamped = basisPoints > 10000n ? 10000n : basisPoints;
  return Number(clamped) / 100;
}

/**
 * Signed ratio in basis points (1% = 100 bps) using BigInt division,
 * returning a number with 0.1 bps precision strictly for display.
 */
export function decimalRatioBps(numerator: string, denominator: string): number {
  const num = parseScaledDecimal(numerator);
  const den = parseScaledDecimal(denominator);
  if (!num || !den || den.scaled === 0n) {
    return 0;
  }
  const { aVal, bVal } = alignPair(num, den);
  if (bVal === 0n) return 0;
  const tenthsOfBps = (aVal * 100000n) / bVal;
  return Number(tenthsOfBps) / 10;
}

/**
 * Display-only conversion for chart rendering (Recharts axes/series).
 * Never feed this back into financial logic.
 */
export function decimalToDisplayNumber(value: string | null | undefined): number {
  const parsed = parseScaledDecimal(value);
  if (!parsed) return 0;
  return Number(scaledToString(parsed));
}
