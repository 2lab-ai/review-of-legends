/** Review limits on the Settings page: how many characters of a pull request's
 *  diff the reviewer agents read (`max_diff_chars`), where that value comes from,
 *  and the draft an admin types to change it. Pure functions; the section itself
 *  is rendered by view-settings.js, its requests run in limits-handlers.js. */

import { relativeTime } from './format.js';

export const LIMITS_NOTE = 'Counted in characters, not lines: a pull request past it is reviewed in part, and the review tells its author to split it into stacked pull requests. Saving applies to the next review attempt.';

const SOURCES = ['dashboard', 'config', 'default'];
const DEFAULT_MAX_DIFF_CHARS = 180000;

function wholeNumber(value, fallback) {
  return Number.isSafeInteger(value) && value > 0 ? value : fallback;
}

/** A positive count of characters as `{ value, text }`: the server's exact digits when it
 *  sent them (a JSON number loses digits past 2**53 and is Infinity past ~1.8e308), else
 *  the number's own; null when neither is one. The config may set any positive integer. */
function count(value, digits) {
  if (typeof digits === 'string' && /^[1-9]\d*$/.test(digits)) return { value: Number(digits), text: digits };
  if (Number.isInteger(value) && value > 0) return { value, text: BigInt(value).toString() };
  return null;
}

function text(value) {
  return typeof value === 'string' && value !== '' ? value : null;
}

/** The server's answer (GET /api/settings/review-limits), with every field checked.
 *  `known` is false when it does not name the value in effect and its source; the
 *  other fields then fall back. `lastKnown` (set by limits-handlers.js) marks a value
 *  shown from before a change the server could not read back. */
export function projectLimits(payload) {
  const raw = payload && typeof payload === 'object' ? payload : {};
  const fallback = { value: DEFAULT_MAX_DIFF_CHARS, text: String(DEFAULT_MAX_DIFF_CHARS) };
  const inEffect = count(raw.max_diff_chars, raw.max_diff_chars_text);
  const config = count(raw.config_max_diff_chars, raw.config_max_diff_chars_text) || fallback;
  return {
    known: SOURCES.includes(raw.source) && inEffect !== null,
    lastKnown: false,
    maxDiffChars: (inEffect || fallback).value,
    maxDiffCharsText: (inEffect || fallback).text,
    source: SOURCES.includes(raw.source) ? raw.source : 'default',
    configMaxDiffChars: config.value,
    configMaxDiffCharsText: config.text,
    min: wholeNumber(raw.min, 10000),
    max: wholeNumber(raw.max, 2000000),
    updatedAt: text(raw.updated_at),
    updatedBy: text(raw.updated_by),
    error: text(raw.error),
  };
}

/** A count of characters, from a number or its exact digits (formatted past 2**53 too). */
export function formatChars(value) {
  const exact = typeof value === 'string' && /^\d+$/.test(value) ? BigInt(value) : Number(value);
  return `${exact.toLocaleString('en-US')} characters`;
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

/** The draft in the field: what the admin typed (even ''), else (null) the value in effect. */
export function limitDraft(model) {
  return model.draft ?? (model.limits ? model.limits.maxDiffCharsText : '');
}

/** The typed draft, checked as the server will: a whole number in range.
 *  Commas, spaces and underscores are accepted as digit separators.
 *  `unchanged`: it names the value already saved on the dashboard. */
export function parseLimitDraft(draft, limits) {
  const refuse = (error) => ({ ok: false, value: null, error, unchanged: false });
  const cleaned = String(draft ?? '').replace(/[\s,_]/g, '');
  if (cleaned === '') return refuse('Type a number of characters.');
  if (!/^\d+$/.test(cleaned)) return refuse('Use digits only, for example 400000.');
  const value = Number(cleaned);
  if (!Number.isSafeInteger(value) || value < limits.min || value > limits.max) {
    return refuse(`Choose from ${limits.min.toLocaleString('en-US')} to ${limits.max.toLocaleString('en-US')} characters.`);
  }
  // A config value is never "saved" on the dashboard: saving it pins it there. Nor is a
  // last-known value: the change since may have replaced it.
  const unchanged = !limits.lastKnown && limits.source === 'dashboard' && value === limits.maxDiffChars;
  return { ok: true, value, error: null, unchanged };
}

const NOT_READ_BACK = 'but the server could not read the limits back, so it cannot tell which limit the next review uses. Reload to check.';
const NOT_UNDERSTOOD = 'The server\'s answer could not be read, so the change is not confirmed. Reload to check.';

/** What a save did, from the server's answer: `{ confirmed, notice }`. `confirmed` (that
 *  value in effect, from the dashboard) hands the field back to the server value.
 *  `limits` null: the write landed and its read-back failed (a 503 marked written). */
export function saveOutcome(limits, value) {
  if (limits === null) return { confirmed: false, notice: `The new limit was saved, ${NOT_READ_BACK}` };
  if (!limits.known) return { confirmed: false, notice: NOT_UNDERSTOOD };
  if (limits.source === 'dashboard' && limits.maxDiffChars === value) {
    return { confirmed: true, notice: 'Limit saved. The next review attempt reads up to this many characters.' };
  }
  return {
    confirmed: false,
    notice: `The server did not confirm the new limit: ${formatChars(limits.maxDiffCharsText)} is in effect, `
      + `${describeLimitSource(limits)}.${limits.error ? ` ${limits.error}` : ''}`,
  };
}

/** What a reset did, from the server's answer (as saveOutcome). */
export function resetOutcome(limits) {
  if (limits === null) return { confirmed: false, notice: `The dashboard limit was removed, ${NOT_READ_BACK}` };
  if (!limits.known) return { confirmed: false, notice: NOT_UNDERSTOOD };
  if (limits.source !== 'dashboard') {
    return { confirmed: true, notice: 'Dashboard limit removed. The service is back on its config value.' };
  }
  return {
    confirmed: false,
    notice: `The server still reports the dashboard limit (${formatChars(limits.maxDiffCharsText)}).${limits.error ? ` ${limits.error}` : ''}`,
  };
}
