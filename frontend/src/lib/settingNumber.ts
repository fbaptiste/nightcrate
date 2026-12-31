export const moonDefaults = { ha: 60, sii: 60, oiii: 90, l: 90, r: 60, g: 90, b: 90 };

export interface NumberLimits {
  min: number;
  max?: number;
  integer?: boolean;
  optional?: boolean;
}

export function settingNumber(draft: string, { min, max, integer, optional }: NumberLimits) {
  if (!draft.trim() && optional) return null;
  const value = Number(draft);
  if (!draft.trim() || !Number.isFinite(value) || (integer && !Number.isSafeInteger(value))
      || value < min || (max !== undefined && value > max)) {
    const range = max === undefined ? `at least ${min}` : `between ${min} and ${max}`;
    return `Enter a ${integer ? "whole " : ""}number ${range}.`;
  }
  return value;
}
