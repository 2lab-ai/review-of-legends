/** Review-limits requests and form handlers shared by app.js and the DOM tests
 *  (test-limits.mjs). The app supplies its current model, render scheduling and
 *  session error handling; only HTTP is faked in the tests. */
import { createCoalescer } from './api.js';
import {
  PENDING_NOTICE, UNCONFIRMED_PENDING_NOTICE, UNVERIFIED_NOTICE, limitDraft, parseLimitDraft, projectLimits, resetOutcome,
  saveBlocked, saveOutcome,
} from './limits.js';
import { syncLimitForm } from './view-settings.js';

/** How long any read may take before the page gives up on it (aborts it) and treats it
 *  as failed, with Reload; after a save or reset's answer, the form is busy at most this
 *  long (the read after the answer is never displaced, so its deadline bounds the wait). */
export const READ_SECONDS = 20;

/** `draft: null` follows the server. One read is in flight at a time (`loading`;
 *  `readAbort` is the latest read's controller, kept after it ends: only that read
 *  applies, and it says a read was ever asked for). An ordinary read (Reload, a setting
 *  event, opening the page) asked for meanwhile runs once after it (`readAgain`); the one
 *  read after a write's answer does not wait: it aborts the one in flight and covers the
 *  reads asked for before it. Every read is given up after READ_SECONDS. `saving` lasts
 *  until the read after the write's answer ends. `change` (the last write's outcome)
 *  survives a failed read until the next successful read, which settles it, or an edit.
 *  `error` is a read's (with Reload; it stays until a read answers), `actionError` a
 *  failed save's or reset's (until the next one). `lostWrite`: a write that got no answer
 *  (or a gateway's 502/504); every successful read checks whether it `shows` what that write
 *  asked for, and until an edit its draft is not resent blind (`blocksResend`). */
export function emptyLimitsModel() {
  return {
    limits: null, draft: null, loading: false, saving: null, error: null, actionError: null, notice: null,
    change: null, lostWrite: null, readAgain: false, readAbort: null,
  };
}

/** A read error, with Reload. */
const readError = (title, detail = null) => ({ title, detail, recovery: 'Reload to read it again.', retryable: true });

/** A save or reset that got no answer, when the read after it does not show what it asked:
 *  it may still take effect (or may never have arrived). */
const UNCONFIRMED_WRITE = {
  title: 'The change was not confirmed',
  detail: 'Its answer never arrived, so it may still take effect.',
  recovery: 'Reload to check again, or save again if it is still needed.',
  retryable: true,
};

/** `coalescer`: createCoalescer options for `refresher`, the coalesced refresh app.js
 *  schedules on a setting event or a stream resync. `timers`: setTimeout/clearTimeout
 *  for the READ_SECONDS deadline. */
export function createLimitHandlers({ getModel, api, render, handleError, coalescer = {}, timers = globalThis }) {
  /** Show a read as in effect. The first one after a save or reset (failed or
   *  unreadable reads do not count) settles it: it says its outcome, hands the field
   *  back to the server value only when it confirms the change, and retires the
   *  change, so a later read (another admin's write) can never settle it again. After
   *  that, a read showing another write drops the notice instead of re-judging it. */
  function showInEffect(model, limits) {
    const shown = model.limits;
    model.limits = limits;
    // A write that got no answer ("cannot reach the server"): this read did reach it. If it
    // shows what the write asked for, nothing is left to say; if not, the write's outcome is
    // unknown (it may still land: later reads keep checking until one shows it, or a new
    // write starts over). Nothing is claimed either way, and the draft stays.
    if (model.lostWrite) {
      if (model.lostWrite.shows(limits)) {
        model.actionError = null;
        model.lostWrite = null;
      } else {
        model.actionError = UNCONFIRMED_WRITE;
      }
    }
    if (model.change) {
      const outcome = model.change.judge(limits);
      model.notice = outcome.notice;
      if (outcome.confirmed) model.draft = null;
      model.change = null;
    } else if (model.notice && shown && ['maxDiffCharsText', 'source', 'updatedAt', 'updatedBy']
      .some((key) => shown[key] !== limits[key])) {
      // Another write since (even of the same value, by someone else): the notice's
      // value or attribution no longer matches the rows beside it.
      model.notice = null;
    }
  }

  /** Keep what is on screen and the draft, marked last known (so it never disables Save
   *  as "Saved"). A notice about the value in effect no longer holds; a write that landed
   *  is still said, naming no value. The error says what went wrong, with Reload. */
  function unconfirmed(model, error) {
    // (Any "no override" an earlier read found may be out of date now.)
    if (model.limits) model.limits = { ...model.limits, lastKnown: true, noOverride: false };
    model.notice = model.change ? model.change.unverified : null;
    model.error = error;
  }

  /** An ordinary read: at once when none is in flight, else once after the one that is. */
  function loadLimitSettings() {
    const model = getModel();
    if (!model.loading) return read(model);
    model.readAgain = true;
  }

  /** `afterWrite`: the read after a write's answer; when it ends, the form is free. */
  async function read(model, { afterWrite = false } = {}) {
    // This read covers every read asked for before it.
    model.readAgain = false;
    // Only for the read after a write's answer is one still in flight (it predates the
    // answer): it is aborted, and only this read applies.
    if (model.loading && model.readAbort) model.readAbort.abort('superseded');
    const abort = new AbortController();
    model.readAbort = abort;
    const current = () => getModel() === model && model.readAbort === abort;
    // Every read ends within READ_SECONDS: past it, it is aborted and fails.
    const deadline = timers.setTimeout(() => abort.abort('timeout'), READ_SECONDS * 1000);
    // The last read's error (and its Reload) stays until this read answers: a retry that
    // stalls too must leave a way to retry.
    model.loading = true;
    render();
    try {
      const payload = await api.reviewLimits({ signal: abort.signal });
      if (current()) {
        const limits = projectLimits(payload);
        if (limits.known) {
          showInEffect(model, limits);
          model.error = null;
        } else {
          unconfirmed(model, readError('The review limit in effect could not be read', limits.error));
        }
      }
    } catch (error) {
      if (abort.signal.aborted && abort.signal.reason === 'timeout') {
        if (current()) unconfirmed(model, readError('The review limit in effect is taking long to read'));
      } else {
        // A stale read's failure still reaches session handling (401), not the model.
        handleError(error, current() ? (described) => {
          if (error.status === 503 && error.body && error.body.source === 'unknown') {
            // The config cannot be read, and the store has no dashboard value
            // (dashboard_web.py): a read all the same. It settles a pending change and
            // offers the form (Use config off; a dashboard value decides without the
            // config); only the count in effect stays unknown: a config or default count
            // shown before stays, marked last known (not saved blind), else the field is
            // blank (a dashboard count is known to be gone). Its diagnostic is the error.
            const previous = model.limits && model.limits.source !== 'dashboard' && model.limits.maxDiffCharsText;
            showInEffect(model, {
              ...projectLimits(error.body), error: null, noOverride: true,
              ...(previous ? { maxDiffCharsText: previous, lastKnown: true } : {}),
            });
            model.error = described;
          } else {
            unconfirmed(model, described);
          }
        } : () => {});
      }
    } finally {
      timers.clearTimeout(deadline);
      if (current()) {
        model.loading = false;
        // The read after a write's answer ends the wait, whatever it found.
        if (afterWrite) model.saving = null;
      }
      render();
      if (current() && model.readAgain) loadLimitSettings();
    }
  }

  function editLimitDraft(value) {
    const model = getModel();
    model.draft = value;
    model.notice = null;
    model.change = null;
    if (model.lostWrite) model.lostWrite.blocksResend = false;
    if (!model.limits) return;
    syncLimitForm(parseLimitDraft(value, model.limits), { busy: model.saving !== null });
  }

  /** `outcome(limits, landed)` is saveOutcome/resetOutcome bound to this change. It
   *  judges reads only once the change has answered: a read before that cannot settle it. */
  async function changeLimits(saving, request, outcome) {
    const model = getModel();
    if (model.saving) return;
    model.saving = saving;
    model.actionError = null;
    model.lostWrite = null;
    model.notice = null;
    model.change = null;
    render();
    let raw;
    try {
      raw = await request();
    } catch (error) {
      // The draft stays for another try; reads (failing or not) leave this error alone.
      handleError(error, (described) => {
        model.actionError = described;
      });
      // No answer at all (status 0), or a gateway's (502, 504) while the write may still be
      // running: it may have landed. A read now shows what is in effect, without claiming
      // what became of the write.
      const lost = !error.status || error.status === 502 || error.status === 504;
      if (lost) {
        model.lostWrite = {
          shows: saving === 'reset'
            ? (limits) => limits.source !== 'dashboard'
            : (limits) => outcome(limits, false).confirmed,
          blocksResend: saving === 'save',
        };
        // What is on screen predates a write that may have landed: no reset (or blind save)
        // against it until the read below shows what is in effect.
        if (model.limits) model.limits = { ...model.limits, lastKnown: true, noOverride: false };
      }
      model.saving = null;
      if (lost && getModel() === model) read(model);
      else render();
      return;
    }
    const answer = projectLimits(raw);
    // The answer acknowledges this write, and only that: another admin may have written
    // since (and this tab may already have read it), so which value is in effect comes
    // from the read that follows, which settles the change. Until it does, the form stays
    // busy, the value on screen (from before this write) is last known, and the notice
    // names no value.
    // Landed: the answer shows this write, or, for a reset, says "unknown" (a DELETE
    // leaves the value in effect to the read after it; a PUT always names its own value,
    // so "unknown" there proves nothing).
    // A reset's acknowledgement is exactly the server's: "unknown" with no count and no error.
    const resetAck = !!raw && raw.source === 'unknown' && raw.max_diff_chars === null
      && raw.max_diff_chars_text === null && !answer.error;
    const landed = (saving === 'reset' && resetAck) || (answer.known && outcome(answer, false).confirmed);
    const change = {
      judge: (limits) => outcome(limits, landed),
      unverified: landed ? UNVERIFIED_NOTICE[saving] : null,
      // Any answered save may have been written: until a read shows what is in effect
      // (or the admin edits), its draft is not sent again.
      blocksResend: saving === 'save',
    };
    model.change = change;
    model.notice = landed ? PENDING_NOTICE[saving] : UNCONFIRMED_PENDING_NOTICE;
    if (model.limits) model.limits = { ...model.limits, lastKnown: true, noOverride: false };
    // At once, even while an ordinary read runs: that read is older than this answer, and
    // this one (which renders) aborts it and covers every read asked for before it.
    if (getModel() === model) {
      read(model, { afterWrite: true });
    } else {
      render();
    }
  }

  function saveLimits() {
    const model = getModel();
    // A last-known value the field shows by itself, or a save that landed and was not
    // read back, could overwrite a newer value: Reload or a new edit first.
    if (!model.limits || model.saving || saveBlocked(model)) return;
    // Judged now, not at render: typing changes the draft without a render, and
    // syncLimitForm already shows a bad draft's error and disables Save.
    const parsed = parseLimitDraft(limitDraft(model), model.limits);
    if (!parsed.ok || parsed.unchanged) return;
    changeLimits('save', () => api.putReviewLimits({ max_diff_chars: parsed.value }, { acknowledgement: true }),
      (limits, landed) => saveOutcome(limits, parsed.value, landed));
  }

  function resetLimits() {
    const model = getModel();
    // A last-known override may be gone already, replaced by one this tab never saw:
    // only a fresh read says what a reset would remove (Save stays available).
    if (!model.limits || model.limits.lastKnown) return;
    changeLimits('reset', () => api.deleteReviewLimits({ acknowledgement: true }), resetOutcome);
  }

  /** Opening the Settings page: a past change's notice and error are not announced
   *  again; a read error stays (with Reload). It reads when nothing was read yet, or
   *  when what is shown could not be confirmed (an error, or a last-known value). */
  function enterLimitSettings() {
    const model = getModel();
    model.notice = null;
    model.actionError = null;
    if (!model.limits || model.error || model.limits.lastKnown) loadLimitSettings();
  }

  // The coalesced refresh a setting event or a stream resync asks for: once the section
  // was opened, also while its first read runs (the change the event announces may
  // postdate that read) or after it failed (the store may be back).
  const refresher = createCoalescer(() => {
    if (getModel().readAbort) loadLimitSettings();
  }, coalescer);

  return { loadLimitSettings, enterLimitSettings, refresher, editLimitDraft, saveLimits, resetLimits };
}
