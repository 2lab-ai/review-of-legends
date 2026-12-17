/** Review-limits requests and form handlers shared by app.js and the DOM tests
 *  (test-limits.mjs). The app supplies its current model, render scheduling and
 *  session error handling; only HTTP is faked in the tests. */
import { createAdminListSync } from './admins.js';
import {
  PENDING_NOTICE, UNCONFIRMED_PENDING_NOTICE, UNVERIFIED_NOTICE, limitDraft, parseLimitDraft, projectLimits, resetOutcome,
  saveOutcome, untouchedLastKnown,
} from './limits.js';
import { syncLimitForm } from './view-settings.js';

/** A fresh model: `limits` is the last read of the limits in effect (limits.js
 *  projectLimits), `draft` what the admin typed (null: the field follows the value in
 *  effect), `saving` is 'save' or 'reset' while a change is in flight and until the
 *  read after its answer settles or fails, and `change` is the last save or reset once
 *  answered: `judge(limits)` (limits.js saveOutcome/resetOutcome) for the first read
 *  that succeeds after it, and `unverified`, what to say while none has (a write that
 *  landed), until that read or the admin typing again retires it.
 *  `requested`: a read was asked for (the section was opened), even one that failed.
 *  `sync` orders reads against save/reset answers the way the admin list does (admins.js). */
export function emptyLimitsModel() {
  return {
    limits: null, draft: null, loading: false, saving: null, error: null, notice: null, loaded: false, change: null,
    requested: false, sync: createAdminListSync(),
  };
}

export function createLimitHandlers({ getModel, api, render, handleError }) {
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

  async function loadLimitSettings() {
    const model = getModel();
    model.requested = true;
    // A read already in flight is marked stale instead, and reads once more
    // (a setting event during the first load, too).
    if (!model.sync.startRead()) return;
    model.loading = true;
    model.error = null;
    render();
    let again = false;
    // The read that follows a save or reset's answer: it ends the wait, whatever it finds.
    const settling = model.saving !== null && model.change !== null;
    // Not when a save/reset answer was applied meanwhile: this read is older (and
    // its failure says nothing about that answer); another read follows.
    const current = () => getModel() === model && model.sync.canApplyRead();
    // Keep what is on screen and the draft, marked last known (so it never disables
    // Save as "Saved"). A notice about the value in effect no longer holds; a write
    // that landed is still said, naming no value. The error says what went wrong,
    // with Reload.
    const unconfirmed = (error) => {
      if (model.limits) model.limits = { ...model.limits, lastKnown: true };
      model.notice = model.change ? model.change.unverified : null;
      model.error = error;
    };
    try {
      const payload = await api.reviewLimits();
      if (current()) {
        const limits = projectLimits(payload);
        if (limits.known) {
          showInEffect(model, limits);
        } else {
          unconfirmed({
            title: 'The review limit in effect could not be read',
            detail: limits.error,
            recovery: 'Reload to read it again.',
            retryable: true,
          });
        }
      }
    } catch (error) {
      // A stale read's failure still reaches session handling (401), not the model.
      handleError(error, current() ? unconfirmed : () => {});
    } finally {
      model.loading = false;
      if (settling) model.saving = null;
      again = model.sync.finishRead();
      render();
    }
    if (again && getModel() === model) loadLimitSettings();
  }

  /** The coalesced refresh a setting event or a stream resync asks for: once the
   *  section was opened, also while its first read runs (the change the event
   *  announces may postdate that read) or after it failed (the store may be back). */
  function refreshLimitSettings() {
    return getModel().requested ? loadLimitSettings() : null;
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
    model.error = null;
    model.notice = null;
    model.change = null;
    render();
    let readNow = false;
    try {
      // The answer acknowledges this write, and only that: another admin may have
      // written since (and this tab may already have read it), so which value is in
      // effect comes from the read that follows, which settles the change. Until it
      // does, the form stays busy, the value on screen (from before this write) is
      // last known, and the notice names no value.
      const ack = outcome(projectLimits(await request()), false);
      model.change = {
        judge: (limits) => outcome(limits, ack.confirmed),
        unverified: ack.confirmed ? UNVERIFIED_NOTICE[saving] : null,
      };
      model.notice = ack.confirmed ? PENDING_NOTICE[saving] : UNCONFIRMED_PENDING_NOTICE;
      if (model.limits) model.limits = { ...model.limits, lastKnown: true };
      readNow = model.sync.applyMutation();
    } catch (error) {
      // The draft stays for another try.
      handleError(error, (described) => {
        model.error = described;
      });
    } finally {
      // Answered: the read that follows frees the form. Failed: nothing changed.
      if (!model.change) model.saving = null;
      render();
    }
    if (readNow && getModel() === model) loadLimitSettings();
  }

  function saveLimits() {
    const model = getModel();
    // A last-known value the field shows by itself is not the admin's: saving it could
    // overwrite a newer one. Typed (even the same number), it is.
    if (!model.limits || model.saving || untouchedLastKnown(model)) return;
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

  return { loadLimitSettings, refreshLimitSettings, editLimitDraft, saveLimits, resetLimits };
}
