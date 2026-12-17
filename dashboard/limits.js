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

/** A positive whole number, past 2**53 too: the config may set one (the dashboard's range stops at 2,000,000). */
function positive(value) {
  return Number.isInteger(value) && value > 0;
}

/** The exact digits of `value`: the server's text when it names the same number, else the number's own. */
function digits(textValue, value) {
  return typeof textValue === 'string' && /^\d+$/.test(textValue) && Number(textValue) === value ? textValue : String(value);
}

function text(value) {
  return typeof value === 'string' && value !== '' ? value : null;
}

/** The server's answer (GET /api/settings/review-limits), with every field checked.
 *  `known` is false when it does not say which value is in effect (a read-back that
 *  failed after a write answers source "unknown"); the other fields then fall back. */
export function projectLimits(payload) {
  const raw = payload && typeof payload === 'object' ? payload : {};
  const known = SOURCES.includes(raw.source) && positive(raw.max_diff_chars);
  const maxDiffChars = positive(raw.max_diff_chars) ? raw.max_diff_chars : DEFAULT_MAX_DIFF_CHARS;
  const configMaxDiffChars = positive(raw.config_max_diff_chars) ? raw.config_max_diff_chars : DEFAULT_MAX_DIFF_CHARS;
  return {
    known,
    maxDiffChars,
    maxDiffCharsText: digits(raw.max_diff_chars_text, maxDiffChars),
    source: SOURCES.includes(raw.source) ? raw.source : 'default',
    configMaxDiffChars,
    configMaxDiffCharsText: digits(raw.config_max_diff_chars_text, configMaxDiffChars),
    min: wholeNumber(raw.min, 10000),
    max: wholeNumber(raw.max, 2000000),
    updatedAt: text(raw.updated_at),
    updatedBy: text(raw.updated_by),
    error: text(raw.error),
  };
}

/** A count of characters, from a number or its exact digits (formatted past 2**53 too). */
export function formatChars(value) {
  const shown = typeof value === 'string' && /^\d+$/.test(value)
    ? BigInt(value).toLocaleString('en-US')
    : Number(value).toLocaleString('en-US');
  return `${shown} characters`;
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

/** The draft in the field: what the admin typed, else (null) the value in effect. */
export function limitDraft(model) {
  if (model.draft !== null && model.draft !== undefined) return model.draft;
  return model.limits ? model.limits.maxDiffCharsText : '';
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
  // A config value is never "saved" on the dashboard: saving it pins it there.
  return { ok: true, value, error: null, unchanged: limits.source === 'dashboard' && value === limits.maxDiffChars };
}

/** Whether a save's answer reports that value from the dashboard. */
export function confirmsSave(limits, value) {
  return limits.known && limits.source === 'dashboard' && limits.maxDiffChars === value;
}

/** Whether a reset's answer reports a value that is not the dashboard's. */
export function confirmsReset(limits) {
  return limits.known && limits.source !== 'dashboard';
}

const NOT_READ_BACK = 'but the server could not read the limits back, so it cannot tell which limit the next review uses. Reload to check.';

/** What a save says, from the server's answer: "saved" only when that value is in effect. */
export function savedLimitNotice(limits, value) {
  if (!limits.known) return `The new limit was saved, ${NOT_READ_BACK}`;
  if (confirmsSave(limits, value)) {
    return 'Limit saved. The next review attempt reads up to this many characters.';
  }
  return `The server did not confirm the new limit: ${formatChars(limits.maxDiffCharsText)} is in effect, `
    + `${describeLimitSource(limits)}.${limits.error ? ` ${limits.error}` : ''}`;
}

/** What a reset says, from the server's answer. */
export function resetLimitNotice(limits) {
  if (!limits.known) return `The dashboard limit was removed, ${NOT_READ_BACK}`;
  if (confirmsReset(limits)) return 'Dashboard limit removed. The service is back on its config value.';
  return `The server still reports the dashboard limit (${formatChars(limits.maxDiffCharsText)}).${limits.error ? ` ${limits.error}` : ''}`;
}
