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
 *  as failed, with Reload; after a save or reset, the form is busy at most this long. */
export const READ_SECONDS = 20;

/** `draft: null` follows the server. `saving` lasts through the read after a write's
 *  answer, at most READ_SECONDS from that answer: `verifying` is that write's change (with
 *  its own deadline `timer`), freed by the newest read when it ends or by that deadline.
 *  `change` survives a failed read until a successful read or an edit. Only the newest
 *  read applies (`readGeneration`, which also says a read was ever asked for). At most
 *  one ordinary read (Reload, a setting event, opening the page) runs at a time
 *  (`ordinaryRead`; one asked for meanwhile runs once after it, `readAgain`); the read
 *  after a write's answer never waits for it. So a tab runs at most two reads, each for
 *  at most READ_SECONDS. `error` is a read's (with Reload; it stays until a read
 *  answers), `actionError` a failed save's or reset's (until the next one). */
export function emptyLimitsModel() {
  return {
    limits: null, draft: null, loading: false, saving: null, error: null, actionError: null, notice: null,
    change: null, verifying: null, readGeneration: 0, ordinaryRead: false, readAgain: false, readAbort: null,
  };
}

const STALLED_READ = {
  title: 'The review limit in effect is taking long to read',
  detail: null,
  recovery: 'Reload to read it again.',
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

  /** The wait after a write's answer is over (the newest read ended, or the write's deadline came). */
  function release(model) {
    if (model.verifying) timers.clearTimeout(model.verifying.timer); // a no-op once it fired
    model.verifying = null;
    model.saving = null;
  }

  /** An ordinary read: at once when none runs, else once after the one that does. */
  function loadLimitSettings() {
    const model = getModel();
    if (model.ordinaryRead) {
      model.readAgain = true;
      return undefined;
    }
    return read(model, { ordinary: true });
  }

  async function read(model, { ordinary }) {
    const generation = ++model.readGeneration;
    const current = () => getModel() === model && generation === model.readGeneration;
    if (ordinary) model.ordinaryRead = true;
    // The read this one replaces (an ordinary one behind which the read after a write did
    // not wait, or the read after a write that an event's read takes over) is aborted:
    // its answer would not apply, and the tab keeps one request in flight.
    if (model.readAbort) model.readAbort.abort('superseded');
    // Every read ends within READ_SECONDS: past it, it is aborted and fails.
    const abort = new AbortController();
    model.readAbort = abort;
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
          unconfirmed(model, {
            title: 'The review limit in effect could not be read',
            detail: limits.error,
            recovery: 'Reload to read it again.',
            retryable: true,
          });
        }
      }
    } catch (error) {
      if (abort.signal.aborted && abort.signal.reason === 'timeout') {
        if (current()) unconfirmed(model, STALLED_READ);
        return;
      }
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
      timers.clearTimeout(deadline);
      if (generation === model.readGeneration) {
        model.loading = false;
        model.readAbort = null;
      }
      // The newest read ends a write's wait, whatever it found. A later write cannot be
      // released by it: until its answer it has no `verifying`, and its answer starts a
      // newer read.
      if (current() && model.verifying) release(model);
      render();
      if (ordinary) {
        model.ordinaryRead = false;
        if (model.readAgain && getModel() === model) {
          model.readAgain = false;
          loadLimitSettings();
        }
      }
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
    let answer;
    try {
      answer = projectLimits(await request());
    } catch (error) {
      // The draft stays for another try; reads (failing or not) leave this error alone.
      handleError(error, (described) => {
        model.actionError = described;
      });
      model.saving = null;
      render();
      return;
    }
    // The answer acknowledges this write, and only that: another admin may have written
    // since (and this tab may already have read it), so which value is in effect comes
    // from the read that follows, which settles the change. Until it does, the form stays
    // busy, the value on screen (from before this write) is last known, and the notice
    // names no value.
    // Landed: the answer shows this write, or, for a reset, says "unknown" (a DELETE
    // leaves the value in effect to the read after it; a PUT always names its own value,
    // so "unknown" there proves nothing).
    const landed = (saving === 'reset' && answer.source === 'unknown')
      || (answer.known && outcome(answer, false).confirmed);
    const change = {
      judge: (limits) => outcome(limits, landed),
      unverified: landed ? UNVERIFIED_NOTICE[saving] : null,
      // Any answered save may have been written: until a read shows what is in effect
      // (or the admin edits), its draft is not sent again.
      blocksResend: saving === 'save',
    };
    model.change = change;
    model.verifying = change;
    // The write's own deadline, from its answer: a read that takes over later (a setting
    // event's) does not extend the wait.
    change.timer = timers.setTimeout(() => {
      if (getModel() !== model || model.verifying !== change) return;
      release(model);
      unconfirmed(model, STALLED_READ);
      render();
    }, READ_SECONDS * 1000);
    model.notice = landed ? PENDING_NOTICE[saving] : UNCONFIRMED_PENDING_NOTICE;
    if (model.limits) model.limits = { ...model.limits, lastKnown: true, noOverride: false };
    // At once, even while an ordinary read runs: reads in flight are older than this
    // answer, and this newer read (which renders) retires them. It ends within
    // READ_SECONDS, which bounds how long the form stays busy.
    if (getModel() === model) read(model, { ordinary: false });
    else render();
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
  // The task does not wait for its read: a second event while that read stalls starts a
  // newer read at once (which aborts it) instead of queueing behind it.
  const refresher = createCoalescer(() => {
    if (getModel().readGeneration > 0) loadLimitSettings();
  }, coalescer);

  return { loadLimitSettings, enterLimitSettings, refresher, editLimitDraft, saveLimits, resetLimits };
}
