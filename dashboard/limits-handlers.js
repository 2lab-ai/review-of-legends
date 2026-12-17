/** Review-limits requests and form handlers shared by app.js and the DOM tests
 *  (test-limits.mjs). The app supplies its current model, render scheduling and
 *  session error handling; only HTTP is faked in the tests. */
import { createAdminListSync } from './admins.js';
import { confirmsReset, confirmsSave, limitDraft, parseLimitDraft, projectLimits, resetLimitNotice, savedLimitNotice } from './limits.js';
import { syncLimitForm } from './view-settings.js';

/** A fresh model: `limits` is the server's answer (limits.js projectLimits),
 *  `draft` what the admin typed (null: the field follows the value in effect),
 *  `saving` is 'save' or 'reset' while a change is in flight. `sync` orders reads
 *  against save/reset answers the way the admin list does (admins.js). */
export function emptyLimitsModel() {
  return {
    limits: null, draft: null, loading: false, saving: null, error: null, notice: null, loaded: false,
    sync: createAdminListSync(),
  };
}

/** The error a read shows when its answer does not say which value is in effect. */
function unconfirmedRead(limits) {
  return {
    title: 'The review limit in effect could not be read',
    detail: limits.error,
    recovery: 'Reload to read it again.',
    retryable: true,
  };
}

export function createLimitHandlers({ getModel, api, render, handleError }) {
  async function loadLimitSettings() {
    const model = getModel();
    // A read already in flight is marked stale instead, and reads once more
    // (a setting event during the first load, too).
    if (!model.sync.startRead()) return;
    model.loading = true;
    model.error = null;
    render();
    let again = false;
    try {
      const payload = await api.reviewLimits();
      // Not when a save/reset answer was applied meanwhile: this read is older.
      if (getModel() === model && model.sync.canApplyRead()) {
        const limits = projectLimits(payload);
        if (limits.known) {
          model.limits = limits;
          model.loaded = true;
        } else {
          // Keep what is on screen (and the draft); say what went wrong, with Reload.
          model.error = unconfirmedRead(limits);
        }
      }
    } catch (error) {
      handleError(error, (described) => {
        model.error = described;
      });
    } finally {
      model.loading = false;
      again = model.sync.finishRead();
      render();
    }
    if (again && getModel() === model) loadLimitSettings();
  }

  function editLimitDraft(value) {
    const model = getModel();
    model.draft = value;
    model.notice = null;
    if (!model.limits) return;
    syncLimitForm(parseLimitDraft(value, model.limits), { busy: model.saving !== null });
  }

  /** `confirmed(limits)`: the answer shows the change in effect; only then does
   *  the field follow the server again (an unconfirmed change keeps the draft). */
  async function changeLimits(saving, request, confirmed, noticeFor) {
    const model = getModel();
    if (model.saving) return;
    model.saving = saving;
    model.error = null;
    model.notice = null;
    render();
    let readNow = false;
    try {
      const limits = projectLimits(await request());
      if (limits.known) {
        model.limits = limits;
        model.loaded = true;
        if (confirmed(limits)) model.draft = null;
      }
      model.notice = noticeFor(limits);
      // This answer may be older than a value another admin tab wrote since (or,
      // unconfirmed, say nothing): read once more, after the read in flight if any.
      readNow = model.sync.applyMutation();
    } catch (error) {
      handleError(error, (described) => {
        model.error = described;
      });
    } finally {
      model.saving = null;
      render();
    }
    if (readNow && getModel() === model) loadLimitSettings();
  }

  function saveLimits() {
    const model = getModel();
    if (!model.limits || model.saving) return;
    // Judged now, not at render: typing changes the draft without a render, and
    // syncLimitForm already shows a bad draft's error and disables Save.
    const parsed = parseLimitDraft(limitDraft(model), model.limits);
    if (!parsed.ok || parsed.unchanged) return;
    changeLimits('save', () => api.putReviewLimits({ max_diff_chars: parsed.value }),
      (limits) => confirmsSave(limits, parsed.value), (limits) => savedLimitNotice(limits, parsed.value));
  }

  function resetLimits() {
    changeLimits('reset', () => api.deleteReviewLimits(), confirmsReset, resetLimitNotice);
  }

  return { loadLimitSettings, editLimitDraft, saveLimits, resetLimits };
}
