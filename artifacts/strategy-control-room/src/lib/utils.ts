import { twMerge } from 'tailwind-merge';

import { clsx, type ClassValue } from 'clsx';

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}

/** "24.000000000" as "24": the broker's share counts arrive with nine decimals. */
export function shareCount(value: string | number | null | undefined): string {
  const parsed = value === null || value === undefined || value === "" ? Number.NaN : Number(value);
  return Number.isFinite(parsed) ? parsed.toLocaleString("en-US", { maximumFractionDigits: 9 }) : "unknown";
}
