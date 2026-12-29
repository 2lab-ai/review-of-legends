/** Review limits on the Settings page: how many characters of a pull request's
 *  diff one reviewer opens (`max_diff_chars`), where that value comes from,
 *  and the draft an admin types to change it. Pure functions; the section itself
 *  is rendered by view-settings.js, its requests run in limits-handlers.js. */

import { relativeTime } from './format.js';

export const LIMITS_NOTE = 'Counted in characters, not lines, for each reviewer the orchestrator calls: a larger pull request is split between several of them. Files nobody opened are named on the review, which then asks its author to split the pull request. Saving applies to the next review attempt.';

const SOURCES = ['dashboard', 'config', 'default'];

function wholeNumber(value, fallback) {
  return Number.isSafeInteger(value) && value > 0 ? value : fallback;
}

/** A positive count of characters as its exact digits: the server's text (a JSON number
 *  loses digits past 2**53 and is Infinity past ~1.8e308; the config may set any positive
 *  integer), else a number small enough to be exact; null when neither is one. */
function count(value, digits) {
  if (typeof digits === 'string' && /^[1-9]\d*$/.test(digits)) {
    // Both given: the number must be what the digits read as (rounded past 2**53, Infinity
    // past ~1.8e308), or neither is believed; the digits keep every digit.
    return value === undefined || value === null || Number(digits) === value ? digits : null;
  }
  const exact = wholeNumber(value, null);
  return exact === null ? null : String(exact);
}

function text(value) {
  return typeof value === 'string' && value !== '' ? value : null;
}

/** The server's answer (GET /api/settings/review-limits), with every field checked.
 *  Counts are digit strings (`maxDiffCharsText`), compared as such. `known` is false
 *  when the answer does not name the value in effect and its source. `lastKnown` (set by limits-handlers.js) marks a value shown from
 *  before a read or change the page could not confirm. */
export function projectLimits(payload) {
  const raw = payload && typeof payload === 'object' ? payload : {};
  const inEffect = count(raw.max_diff_chars, raw.max_diff_chars_text);
  // Shown and compared only when `known`: no invented value or source otherwise.
  return {
    // A config or default value that comes with an error is a fallback (an older server's
    // answer when its store could not be read), not the value in effect.
    known: SOURCES.includes(raw.source) && inEffect !== null && !(raw.source !== 'dashboard' && text(raw.error)),
    lastKnown: false,
    maxDiffCharsText: inEffect,
    source: raw.source,
    // Null when the server could not read the config.
    configMaxDiffCharsText: count(raw.config_max_diff_chars, raw.config_max_diff_chars_text),
    min: wholeNumber(raw.min, 10000),
    max: wholeNumber(raw.max, 2000000),
    updatedAt: text(raw.updated_at),
    updatedBy: text(raw.updated_by),
    error: text(raw.error),
  };
}

/** A count of characters from its digits (formatted exactly past 2**53 too). */
export function formatChars(digits) {
  return `${BigInt(digits).toLocaleString('en-US')} characters`;
}

/** Where the value in effect comes from, in words. */
export function describeLimitSource(limits, now = Date.now()) {
  if (limits.source === 'dashboard') {
    const who = limits.updatedBy ? ` by ${limits.updatedBy}` : '';
    const when = limits.updatedAt ? `, ${relativeTime(limits.updatedAt, now)}` : '';
    return `set on this dashboard${who}${when}`;
  }
  if (limits.source === 'config') return 'from config/reviewer.json (max_diff_chars)';
  if (limits.source === 'unknown') {
    // Last known without a read that found no override: a change since (a save from the
    // blank form) may have set one.
    return limits.lastKnown && !limits.noOverride ? 'could not be confirmed'
      : 'config/reviewer.json could not be read, and no dashboard value is set';
  }
  return 'the built-in default (config/reviewer.json sets none)';
}

/** The draft in the field: what the admin typed (even ''), else (null) the value in effect. */
export function limitDraft(model) {
  return model.draft ?? ((model.limits && model.limits.maxDiffCharsText) || '');
}

/** Whether Save stays off over a last-known value: the field filled it in by itself, or
 *  the draft is a save the server answered and no read has shown since (limits-handlers.js
 *  `change.blocksResend`). Typing a value (even the same number) or a successful read lifts it. */
export function saveBlocked(model) {
  return !!model.limits && model.limits.lastKnown
    && (model.draft === null || (!!model.change && model.change.blocksResend)
      || (!!model.lostWrite && model.lostWrite.blocksResend));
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
  const unchanged = !limits.lastKnown && limits.source === 'dashboard' && String(value) === limits.maxDiffCharsText;
  return { ok: true, value, error: null, unchanged };
}

/** What a save or reset says once the server acknowledged it, before the read after it
 *  says which limit is in effect (another admin may have written since). */
export const PENDING_NOTICE = {
  save: 'Limit saved. Reading which limit the next review uses...',
  reset: 'Dashboard limit removed. Reading which limit the next review uses...',
};

/** What a save or reset that landed says when the read after it failed: still no value
 *  named, and a warning not to repeat the write blind. */
export const UNVERIFIED_NOTICE = {
  save: 'Limit saved, but the limit in effect could not be read. Reload to check it before saving again.',
  reset: 'Dashboard limit removed, but the limit in effect could not be read. Reload to check it before changing it again.',
};

/** The same, for an answer that did not confirm the change (no value named before the read). */
export const UNCONFIRMED_PENDING_NOTICE = 'The server did not confirm the change. Reading which limit the next review uses...';

/** The value in effect for a notice: no relative time, and said in words when the
 *  config cannot be read and no dashboard value is set (no count is known). */
function inEffect(limits) {
  if (limits.source === 'unknown') return 'no dashboard value is set, and the config could not be read';
  // No relative time: a notice keeps its text while time passes, and must not disagree
  // with the Source row recomputed beside it.
  return `${formatChars(limits.maxDiffCharsText)}, ${describeLimitSource({ ...limits, updatedAt: null })}`;
}

function replacedSince(limits) {
  // Not on the dashboard any more (removed since): the number may even be the same.
  return limits.source === 'dashboard'
    ? `another value is in effect now: ${inEffect(limits)}.`
    : `it is no longer set; in effect: ${inEffect(limits)}.`;
}

/** What a save did, judged against `limits` (a known answer or read; limits-handlers.js
 *  checks `known` first):
 *  `{ confirmed, notice }`. `confirmed` (that value in effect, from the dashboard)
 *  settles the save and hands the field back to the server value. `landed`: the server
 *  acknowledged this very write, so a different value means another admin wrote since. */
export function saveOutcome(limits, value, landed = false) {
  if (limits.source === 'dashboard' && limits.maxDiffCharsText === String(value)) {
    return { confirmed: true, notice: 'Limit saved. The next review attempt lets each reviewer open up to this many characters.' };
  }
  if (landed) return { confirmed: false, notice: `Your limit was saved, but ${replacedSince(limits)}` };
  return {
    confirmed: false,
    notice: `The server did not confirm the new limit; in effect: ${inEffect(limits)}.${limits.error ? ` ${limits.error}` : ''}`,
  };
}

/** What a reset did (as saveOutcome). */
export function resetOutcome(limits, landed = false) {
  if (limits.source === 'unknown') {
    // No dashboard value is set (the reset holds), but the config's value is not known:
    // not "confirmed", so the field keeps what the admin typed instead of going blank.
    return { confirmed: false, notice: 'Dashboard limit removed. The config could not be read, so the limit the next review uses is not known.' };
  }
  if (limits.source !== 'dashboard') {
    return { confirmed: true, notice: 'Dashboard limit removed. The service is back on its config value.' };
  }
  if (landed) return { confirmed: false, notice: `The dashboard limit was removed, but ${replacedSince(limits)}` };
  return {
    confirmed: false,
    notice: `The server still reports the dashboard limit (${formatChars(limits.maxDiffCharsText)}).${limits.error ? ` ${limits.error}` : ''}`,
  };
}
