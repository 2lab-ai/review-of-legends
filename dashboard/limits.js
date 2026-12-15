/** Review limits on the Settings page: how many characters of a pull request's
 *  diff the reviewer agents read (`max_diff_chars`), where that value comes from,
 *  and the draft an admin types to change it. Pure functions; the section itself
 *  is rendered by view-settings.js. */

import { relativeTime } from './format.js';

export const LIMITS_NOTE = 'Counted in characters, not lines: a pull request past it is reviewed in part, and the review tells its author to split it into stacked pull requests. Saving applies to the next review attempt.';

const SOURCES = ['dashboard', 'config', 'default'];

function wholeNumber(value, fallback) {
  return Number.isSafeInteger(value) && value > 0 ? value : fallback;
}

function text(value) {
  return typeof value === 'string' && value !== '' ? value : null;
}

/** The server's answer (GET /api/settings/review-limits), with every field checked. */
export function projectLimits(payload) {
  const raw = payload && typeof payload === 'object' ? payload : {};
  const fallback = wholeNumber(raw.default, 180000);
  return {
    maxDiffChars: wholeNumber(raw.max_diff_chars, fallback),
    source: SOURCES.includes(raw.source) ? raw.source : 'default',
    configMaxDiffChars: wholeNumber(raw.config_max_diff_chars, fallback),
    min: wholeNumber(raw.min, 10000),
    max: wholeNumber(raw.max, 2000000),
    defaultMaxDiffChars: fallback,
    updatedAt: text(raw.updated_at),
    updatedBy: text(raw.updated_by),
    error: text(raw.error),
  };
}

export function formatChars(value) {
  return `${Number(value).toLocaleString('en-US')} characters`;
}

/** Where the value in effect comes from, in words. */
export function describeLimitSource(limits, now = Date.now()) {
  if (limits.source === 'dashboard') {
    const who = limits.updatedBy ? ` by ${limits.updatedBy}` : '';
    const when = limits.updatedAt ? `, ${relativeTime(limits.updatedAt, now)}` : '';
    return `set on this dashboard${who}${when}`;
  }
  if (limits.source === 'config') return 'from config/reviewer.json (max_diff_chars)';
  return 'the built-in default (config/reviewer.json sets none)';
}

/** The typed draft, checked as the server will: a whole number in range.
 *  Commas, spaces and underscores are accepted as digit separators. */
export function parseLimitDraft(draft, limits) {
  const cleaned = String(draft ?? '').replace(/[\s,_]/g, '');
  if (cleaned === '') return { ok: false, value: null, errors: ['Type a number of characters.'] };
  if (!/^\d+$/.test(cleaned)) return { ok: false, value: null, errors: ['Use digits only, for example 400000.'] };
  const value = Number(cleaned);
  if (!Number.isSafeInteger(value) || value < limits.min || value > limits.max) {
    return {
      ok: false,
      value: null,
      errors: [`Choose from ${limits.min.toLocaleString('en-US')} to ${limits.max.toLocaleString('en-US')} characters.`],
    };
  }
  return { ok: true, value, errors: [] };
}

/** What a save says, from the server's answer: "saved" only when that value is in effect. */
export function savedLimitNotice(limits, value) {
  if (limits.source === 'dashboard' && limits.maxDiffChars === value) {
    return 'Limit saved. The next review attempt reads up to this many characters.';
  }
  return `The server did not confirm the new limit: ${formatChars(limits.maxDiffChars)} is in effect, `
    + `${describeLimitSource(limits)}.${limits.error ? ` ${limits.error}` : ''}`;
}

/** What a reset says, from the server's answer. */
export function resetLimitNotice(limits) {
  if (limits.source !== 'dashboard') return 'Dashboard limit removed. The service is back on its config value.';
  return `The server still reports the dashboard limit (${formatChars(limits.maxDiffChars)}).${limits.error ? ` ${limits.error}` : ''}`;
}

/** The draft to show after a load: the value in effect, unless the admin is typing. */
export function nextLimitDraft(draft, touched, limits) {
  return touched ? draft : String(limits.maxDiffChars);
}
