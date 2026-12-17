/** Review-limits requests and form handlers shared by app.js and the DOM tests
 *  (test-limits.mjs). The app supplies its current model, render scheduling and
 *  session error handling; only HTTP is faked in the tests. */
import { createCoalescer } from './api.js';
import {
  PENDING_NOTICE, UNCONFIRMED_PENDING_NOTICE, UNVERIFIED_NOTICE, limitDraft, parseLimitDraft, projectLimits, resetOutcome,
  saveBlocked, saveOutcome,
} from './limits.js';
import { syncLimitForm } from './view-settings.js';

/** How long the read after a save or reset may keep the form busy before the page
 *  stops waiting and asks for a reload (the write is not sent again). */
export const VERIFY_SECONDS = 20;

/** `draft: null` follows the server. `saving` lasts through the read after a write's
 *  answer (at most VERIFY_SECONDS): `verifying` is that write's change (with its deadline
 *  `timer`), and only a read started for it frees the form. `change` survives a failed
 *  read until a successful read or an edit. Only the newest read applies
 *  (`readGeneration`, which also says a read was ever asked for); a write's answer starts
 *  one, so no older read outlives it. `error` is a read's (with Reload; it stays until a
 *  read answers), `actionError` a failed save's or reset's (until the next one). */
export function emptyLimitsModel() {
  return {
    limits: null, draft: null, loading: false, saving: null, error: null, actionError: null, notice: null,
    loaded: false, change: null, verifying: null, readGeneration: 0, readAbort: null,
  };
}

const STALLED_READ = {
  title: 'The review limit in effect is taking long to read',
  detail: null,
  recovery: 'Reload to read it again. The change was not sent again.',
  retryable: true,
};

/** `coalescer`: createCoalescer options for `refresher`, the coalesced refresh app.js
 *  schedules on a setting event or a stream resync. `timers`: setTimeout/clearTimeout
 *  for the VERIFY_SECONDS deadline. */
export function createLimitHandlers({ getModel, api, render, handleError, coalescer = {}, timers = globalThis }) {
  /** Show a read as in effect. The first one after a save or reset (failed or
   *  unreadable reads do not count) settles it: it says its outcome, hands the field
   *  back to the server value only when it confirms the change, and retires the
   *  change, so a later read (another admin's write) can never settle it again. After
   *  that, a read showing another write drops the notice instead of re-judging it. */
  function showInEffect(model, limits) {
    const shown = model.limits;
    model.limits = limits;
    model.loaded = true;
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

  /** The wait after a write's answer is over (its read ended, or took too long). */
  function release(model) {
    if (model.verifying && model.verifying.timer !== null) timers.clearTimeout(model.verifying.timer);
    model.verifying = null;
    model.saving = null;
  }

  async function loadLimitSettings() {
    const model = getModel();
    // Every read starts at once (a setting event's, or the one after a write's answer,
    // is never held behind a stalled one), and only the newest applies. The one it
    // replaces is aborted, so stalled reads do not pile up on the connection pool.
    const generation = ++model.readGeneration;
    const current = () => getModel() === model && generation === model.readGeneration;
    if (model.readAbort) model.readAbort.abort();
    const abort = typeof AbortController === 'function' ? new AbortController() : null;
    model.readAbort = abort;
    // The last read's error (and its Reload) stays until this read answers: a retry that
    // stalls too must leave a way to retry.
    model.loading = true;
    render();
    try {
      const payload = await api.reviewLimits({ signal: abort ? abort.signal : null });
      if (current()) {
        const limits = projectLimits(payload);
        if (limits.known) {
          showInEffect(model, limits);
          model.error = null;
        } else {
          unconfirmed(model, {
            title: 'The review limit in effect could not be read',
            detail: limits.error,
            recovery: 'Reload to read it again.',
            retryable: true,
          });
        }
      }
    } catch (error) {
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
    } finally {
      if (generation === model.readGeneration) {
        model.loading = false;
        model.readAbort = null;
      }
      // The newest read ends a write's wait, whatever it found. A later write cannot be
      // released by it: until its answer it has no `verifying`, and its answer starts a
      // newer read.
      if (current() && model.verifying) release(model);
      render();
    }
  }

  function editLimitDraft(value) {
    const model = getModel();
    model.draft = value;
    model.notice = null;
    model.change = null;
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
    model.notice = null;
    model.change = null;
    render();
    let answered = false;
    try {
      // The answer acknowledges this write, and only that: another admin may have
      // written since (and this tab may already have read it), so which value is in
      // effect comes from the read that follows, which settles the change. Until it
      // does, the form stays busy, the value on screen (from before this write) is
      // last known, and the notice names no value.
      const answer = projectLimits(await request());
      // Landed: the answer shows this write, or, for a reset, says "unknown" (a DELETE
      // leaves the value in effect to the read after it; a PUT always names its own value,
      // so "unknown" there proves nothing).
      const landed = (saving === 'reset' && answer.source === 'unknown')
        || (answer.known && outcome(answer, false).confirmed);
      const change = {
        timer: null,
        judge: (limits) => outcome(limits, landed),
        unverified: landed ? UNVERIFIED_NOTICE[saving] : null,
        // Any answered save may have been written: until a read shows what is in effect
        // (or the admin edits), its draft is not sent again.
        blocksResend: saving === 'save',
      };
      model.change = change;
      model.verifying = change;
      model.notice = landed ? PENDING_NOTICE[saving] : UNCONFIRMED_PENDING_NOTICE;
      if (model.limits) model.limits = { ...model.limits, lastKnown: true, noOverride: false };
      answered = true;
      change.timer = timers.setTimeout(() => {
        change.timer = null;
        if (getModel() !== model || model.verifying !== change) return;
        release(model);
        unconfirmed(model, STALLED_READ);
        render();
      }, VERIFY_SECONDS * 1000);
    } catch (error) {
      // The draft stays for another try; reads (failing or not) leave this error alone.
      handleError(error, (described) => {
        model.actionError = described;
      });
    } finally {
      // Answered: the read that follows frees the form. Failed: nothing changed.
      if (!answered) model.saving = null;
      render();
    }
    // At once: reads in flight are older than this answer, and this newer read retires them.
    if (answered && getModel() === model) loadLimitSettings();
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
    changeLimits('save', () => api.putReviewLimits({ max_diff_chars: parsed.value }),
      (limits, landed) => saveOutcome(limits, parsed.value, landed));
  }

  function resetLimits() {
    const model = getModel();
    // A last-known override may be gone already, replaced by one this tab never saw:
    // only a fresh read says what a reset would remove (Save stays available).
    if (!model.limits || model.limits.lastKnown) return;
    changeLimits('reset', () => api.deleteReviewLimits(), resetOutcome);
  }

  /** Opening the Settings page: a past change's notice and error are not announced
   *  again; a read error stays (with Reload). It reads when nothing was read yet, or
   *  when what is shown could not be confirmed (an error, or a last-known value). */
  function enterLimitSettings() {
    const model = getModel();
    model.notice = null;
    model.actionError = null;
    if (!model.loaded || model.error || (model.limits && model.limits.lastKnown)) loadLimitSettings();
  }

  // The coalesced refresh a setting event or a stream resync asks for: once the section
  // was opened, also while its first read runs (the change the event announces may
  // postdate that read) or after it failed (the store may be back).
  const refresher = createCoalescer(() => (getModel().readGeneration > 0 ? loadLimitSettings() : null), coalescer);

  return { loadLimitSettings, enterLimitSettings, refresher, editLimitDraft, saveLimits, resetLimits };
}
