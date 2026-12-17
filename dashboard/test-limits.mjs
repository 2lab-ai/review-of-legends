/** Review limits on the Settings page: projection, the typed draft, the
 *  source line, the rendered section (dom-shim.js), and the request handlers
 *  app.js uses (limits-handlers.js), with only HTTP faked. */

import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { afterEach, beforeEach, describe, it } from 'node:test';
import { fileURLToPath } from 'node:url';

import { createDomShim, findById } from './dom-shim.js';
import { createLimitHandlers, emptyLimitsModel } from './limits-handlers.js';
import {
  describeLimitSource, formatChars, limitDraft, parseLimitDraft, projectLimits, resetLimitNotice, savedLimitNotice,
} from './limits.js';
import { renderLimitSettings, syncLimitForm } from './view-settings.js';

const CONFIG = {
  max_diff_chars: 180000, source: 'config', config_max_diff_chars: 180000,
  min: 10000, max: 2000000, updated_at: null, updated_by: null,
};
const DASHBOARD = {
  ...CONFIG, max_diff_chars: 400000, source: 'dashboard',
  updated_at: '2026-12-15T00:00:00+00:00', updated_by: 'admin@company.example',
};
/** A save or reset whose read-back failed (dashboard_web.py LIMITS_READ_BACK_FAILED). */
const UNREAD = {
  ...CONFIG, max_diff_chars: null, max_diff_chars_text: null, source: 'unknown',
  error: 'The change was saved, but the store could not be read back; reload to see the current limit.',
};
const NOW = Date.parse('2026-12-15T01:00:00Z');
const settle = () => new Promise((resolve) => setImmediate(resolve));

let previousDocument;
beforeEach(() => {
  previousDocument = globalThis.document;
  globalThis.document = createDomShim().document;
});
afterEach(() => { globalThis.document = previousDocument; });

function render(payload, { readOnly = false, draft = null, saving = null, onSave = () => {}, onReset = () => {} } = {}) {
  const model = { ...emptyLimitsModel(), limits: projectLimits(payload), draft, saving, loaded: true };
  return renderLimitSettings({ model, readOnly, now: NOW, onDraft: () => {}, onSave, onReset, onReload: () => {} });
}

describe('review limits projection', () => {
  it('keeps a valid answer and falls back for anything malformed', () => {
    const projected = projectLimits(DASHBOARD);
    assert.equal(projected.known, true);
    assert.equal(projected.maxDiffChars, 400000);
    assert.equal(projected.maxDiffCharsText, '400000');
    assert.equal(projected.source, 'dashboard');
    assert.equal(projected.updatedBy, 'admin@company.example');
    const broken = projectLimits({ max_diff_chars: 'lots', source: 'elsewhere', min: -1 });
    assert.equal(broken.known, false);
    assert.equal(broken.maxDiffChars, 180000);
    assert.equal(broken.source, 'default');
    assert.equal(broken.min, 10000);
    assert.equal(projectLimits(null).maxDiffChars, 180000);
  });

  it('marks an answer without a value in effect as not known', () => {
    assert.equal(projectLimits(UNREAD).known, false);
  });

  it('shows a config value past 2**53 with its exact digits, never the default', () => {
    const big = '9223372036854775807';
    const payload = JSON.parse(`{"max_diff_chars": ${big}, "max_diff_chars_text": "${big}", "source": "config",`
      + ` "config_max_diff_chars": ${big}, "config_max_diff_chars_text": "${big}", "min": 10000, "max": 2000000}`);
    const limits = projectLimits(payload);
    assert.equal(limits.known, true);
    assert.equal(formatChars(limits.maxDiffCharsText), '9,223,372,036,854,775,807 characters');
    const shown = render(payload, { readOnly: true }).textContent;
    assert.match(shown, /9,223,372,036,854,775,807 characters/);
    assert.doesNotMatch(shown, /180,000/);
    // Without the text field, the number is still shown (rounded), not replaced by 180,000.
    const bare = projectLimits(JSON.parse(`{"max_diff_chars": ${big}, "source": "config", "config_max_diff_chars": ${big}}`));
    assert.equal(bare.maxDiffChars, 9223372036854775807);
  });

  it('names where the value comes from', () => {
    assert.match(describeLimitSource(projectLimits(DASHBOARD), NOW), /^set on this dashboard by admin@company\.example, /);
    assert.equal(describeLimitSource(projectLimits(CONFIG), NOW), 'from config/reviewer.json (max_diff_chars)');
    assert.match(describeLimitSource(projectLimits({ ...CONFIG, source: 'default' }), NOW), /built-in default/);
  });
});

describe('review limits draft', () => {
  const limits = projectLimits(CONFIG);

  it('accepts a whole number in range, with digit separators', () => {
    assert.deepEqual(parseLimitDraft('400,000', limits), { ok: true, value: 400000, error: null, unchanged: false });
    assert.deepEqual(parseLimitDraft(' 400_000 ', limits), { ok: true, value: 400000, error: null, unchanged: false });
  });

  it('refuses what the server would refuse', () => {
    for (const draft of ['', 'lots', '4e5', '400000.5', '-5', '9999', '2000001']) {
      assert.equal(parseLimitDraft(draft, limits).ok, false, draft);
    }
    assert.deepEqual(parseLimitDraft('9999', limits),
      { ok: false, value: null, error: 'Choose from 10,000 to 2,000,000 characters.', unchanged: false });
  });

  it('follows the server until the admin types, and keeps what is typed, even an empty field', () => {
    assert.equal(limitDraft({ limits, draft: null }), '180000');
    assert.equal(limitDraft({ limits, draft: '123' }), '123');
    assert.equal(limitDraft({ limits, draft: '' }), '');
  });

  it('calls a draft equal to the saved dashboard value unchanged', () => {
    const saved = projectLimits(DASHBOARD);
    assert.equal(parseLimitDraft('400,000', saved).unchanged, true);
    assert.equal(parseLimitDraft('500000', saved).unchanged, false);
    // A config value is never "saved" on the dashboard: saving it pins it there.
    assert.equal(parseLimitDraft('180000', limits).unchanged, false);
  });
});

describe('review limits notices', () => {
  it('says saved only when the server reports that value from the dashboard', () => {
    assert.match(savedLimitNotice(projectLimits(DASHBOARD), 400000), /^Limit saved/);
    const fallback = savedLimitNotice(projectLimits({ ...CONFIG, error: 'The dashboard store could not be read.' }), 400000);
    assert.match(fallback, /^The server did not confirm the new limit: 180,000 characters is in effect/);
    assert.match(fallback, /store could not be read/);
    assert.match(resetLimitNotice(projectLimits(CONFIG)), /^Dashboard limit removed/);
    assert.match(resetLimitNotice(projectLimits(DASHBOARD)), /still reports the dashboard limit/);
  });

  it('needs both the dashboard source and the requested number to say saved', () => {
    // The config reporting the requested number, and another admin's value on the dashboard.
    assert.doesNotMatch(savedLimitNotice(projectLimits({ ...CONFIG, max_diff_chars: 400000 }), 400000), /^Limit saved/);
    assert.doesNotMatch(savedLimitNotice(projectLimits({ ...DASHBOARD, max_diff_chars: 500000 }), 400000), /^Limit saved/);
  });

  it('never names a value in effect when the server could not read it back', () => {
    const limits = projectLimits(UNREAD);
    for (const notice of [savedLimitNotice(limits, 400000), resetLimitNotice(limits)]) {
      assert.doesNotMatch(notice, /in effect|back on its config/);
      assert.match(notice, /Reload to check/);
    }
  });
});

describe('review limits section', () => {
  it('shows the value in effect and its source to a read-only account, with no form', () => {
    const section = render(CONFIG, { readOnly: true });
    const shown = section.textContent;
    assert.match(shown, /Review limits/);
    assert.match(shown, /180,000 characters/);
    assert.match(shown, /from config\/reviewer\.json/);
    assert.match(shown, /Read-only account/);
    assert.equal(findById(section, 'limits-input'), null);
  });

  it('gives the admin a field, a save button and, for a dashboard value, a way back to the config', () => {
    const resets = [];
    const section = render(DASHBOARD, { draft: '500000', onReset: () => resets.push(1) });
    assert.match(section.textContent, /Config default/);
    assert.equal(findById(section, 'limits-input').value, '500000');
    assert.equal(findById(section, 'limits-save').disabled, false);
    const reset = findById(section, 'limits-reset');
    assert.ok(reset);
    reset.dispatchEvent(new Event('click'));
    assert.equal(resets.length, 1);
  });

  it('submits on every submit and leaves the judging to onSave (typing does not re-render)', () => {
    const saves = [];
    // Rendered with the saved value (Save off); the admin then types without a render.
    const section = render(DASHBOARD, { onSave: () => saves.push(1) });
    const form = section.childNodes.find((node) => node.tagName === 'FORM');
    form.dispatchEvent(Object.assign(new Event('submit'), { preventDefault() {} }));
    assert.equal(saves.length, 1);
  });

  it('relabels the button while typing: Saved only for the saved value', () => {
    const section = render(DASHBOARD);
    const button = findById(section, 'limits-save');
    assert.equal(button.textContent, 'Saved');
    const limits = projectLimits(DASHBOARD);
    syncLimitForm(parseLimitDraft('500000', limits));
    assert.equal(button.textContent, 'Save limit');
    assert.equal(button.disabled, false);
    syncLimitForm(parseLimitDraft('400000', limits));
    assert.equal(button.textContent, 'Saved');
    assert.equal(button.disabled, true);
    syncLimitForm(parseLimitDraft('5', limits));
    assert.equal(button.disabled, true);
    assert.equal(findById(section, 'limits-errors').textContent, 'Choose from 10,000 to 2,000,000 characters.');
    assert.equal(findById(section, 'limits-errors').hidden, false);
  });

  it('disables save for a bad draft and for the value already saved', () => {
    assert.equal(findById(render(DASHBOARD, { draft: '5' }), 'limits-save').disabled, true);
    assert.equal(findById(render(DASHBOARD), 'limits-save').disabled, true);
    assert.equal(findById(render(CONFIG), 'limits-reset'), null, 'a config value has nothing to reset');
  });
});

/** The real handlers on a model, an api whose every call waits for the test to answer it,
 *  and a render that rebuilds the section (as app.js does) unless `typing` holds it. */
function harness(initial = null) {
  const calls = [];
  const api = {};
  for (const method of ['reviewLimits', 'putReviewLimits', 'deleteReviewLimits']) {
    api[method] = (...args) => new Promise((resolve, reject) => { calls.push({ method, args, resolve, reject }); });
  }
  const model = emptyLimitsModel();
  if (initial) {
    model.limits = projectLimits(initial);
    model.loaded = true;
  }
  let tree = null;
  const handlers = createLimitHandlers({
    getModel: () => model, api, render,
    handleError: (error, assign) => assign({ title: error.message, retryable: true }),
  });
  function render() {
    tree = renderLimitSettings({
      model, now: NOW, onDraft: handlers.editLimitDraft, onSave: handlers.saveLimits,
      onReset: handlers.resetLimits, onReload: handlers.loadLimitSettings,
    });
  }
  render();
  const named = (method) => calls.filter((call) => call.method === method);
  return { calls, named, model, handlers, tree: () => tree };
}

describe('review limits handlers', () => {
  it('a setting event during the first load reads once more, and the newer value wins', async () => {
    const { named, model, handlers } = harness();
    handlers.loadLimitSettings();
    handlers.loadLimitSettings(); // the coalescer, on a setting event while the first GET runs
    assert.equal(named('reviewLimits').length, 1, 'one read in flight at a time');
    named('reviewLimits')[0].resolve(DASHBOARD);
    await settle();
    assert.equal(named('reviewLimits').length, 2, 'the change the event announced is read');
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(model.limits.maxDiffChars, 500000);
  });

  it('drops a read that started before a save answered, and reads exactly once more', async () => {
    const { named, model, handlers } = harness(DASHBOARD);
    handlers.loadLimitSettings();
    handlers.editLimitDraft('500000');
    handlers.saveLimits();
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(model.limits.maxDiffChars, 500000);
    assert.match(model.notice, /^Limit saved/);
    named('reviewLimits')[0].resolve(DASHBOARD); // started before the save: older
    await settle();
    assert.equal(model.limits.maxDiffChars, 500000, 'the older read is not applied');
    assert.equal(named('reviewLimits').length, 2, 'exactly one fresh read follows');
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(named('reviewLimits').length, 2);
  });

  it('a late save answer is followed by a read, whose newer value from another tab wins', async () => {
    const { named, model, handlers } = harness(DASHBOARD);
    handlers.editLimitDraft('500000');
    handlers.saveLimits();
    handlers.loadLimitSettings(); // another tab saved 600,000 meanwhile
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 600000 });
    await settle();
    assert.equal(model.limits.maxDiffChars, 600000);
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 }); // this tab's late answer
    await settle();
    assert.equal(named('reviewLimits').length, 2, 'the save answer is read over once more');
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 600000 });
    await settle();
    assert.equal(model.limits.maxDiffChars, 600000);
  });

  it('typing then submitting saves the typed value (no render in between)', async () => {
    const { named, handlers, tree } = harness(DASHBOARD);
    const section = tree();
    const input = findById(section, 'limits-input');
    input.value = '500,000';
    input.dispatchEvent(new Event('input'));
    const button = findById(section, 'limits-save');
    assert.equal(button.disabled, false);
    assert.equal(button.textContent, 'Save limit');
    const form = section.childNodes.find((node) => node.tagName === 'FORM');
    form.dispatchEvent(Object.assign(new Event('submit'), { preventDefault() {} }));
    assert.equal(named('putReviewLimits').length, 1);
    assert.deepEqual(named('putReviewLimits')[0].args, [{ max_diff_chars: 500000 }]);
    // A second submit while the save is in flight sends nothing.
    handlers.saveLimits();
    assert.equal(named('putReviewLimits').length, 1);
  });

  it('an unconfirmed save keeps the typed draft and never offers the fallback value', async () => {
    const { named, model, handlers, tree } = harness({ ...DASHBOARD, max_diff_chars: 300000 });
    handlers.editLimitDraft('400000');
    handlers.saveLimits();
    named('putReviewLimits')[0].resolve(UNREAD);
    await settle();
    assert.equal(model.draft, '400000');
    assert.equal(model.limits.maxDiffChars, 300000, 'what was on screen stays, not the 180,000 fallback');
    assert.doesNotMatch(model.notice, /in effect/);
    assert.equal(findById(tree(), 'limits-input').value, '400000');
    // The save answer is followed by a read; Save sends what was typed, not 180,000.
    named('reviewLimits')[0].reject(new Error('store locked'));
    await settle();
    handlers.saveLimits();
    assert.deepEqual(named('putReviewLimits')[1].args, [{ max_diff_chars: 400000 }]);
  });

  it('a save the server answers with another value keeps the draft for another try', async () => {
    const { named, model, handlers } = harness(CONFIG);
    handlers.editLimitDraft('400000');
    handlers.saveLimits();
    named('putReviewLimits')[0].resolve(CONFIG);
    await settle();
    assert.equal(model.limits.maxDiffChars, 180000);
    assert.equal(model.draft, '400000');
    assert.match(model.notice, /^The server did not confirm the new limit/);
  });

  it('a confirmed save hands the field back to the server value', async () => {
    const { named, model, handlers } = harness(CONFIG);
    handlers.editLimitDraft('400000');
    handlers.saveLimits();
    named('putReviewLimits')[0].resolve(DASHBOARD);
    await settle();
    assert.equal(model.draft, null);
    assert.equal(limitDraft(model), '400000');
  });

  it('a read that does not say which value is in effect keeps the screen and asks for a reload', async () => {
    const { named, model, handlers } = harness(DASHBOARD);
    handlers.loadLimitSettings();
    named('reviewLimits')[0].resolve(UNREAD);
    await settle();
    assert.equal(model.limits.maxDiffChars, 400000);
    assert.equal(model.error.retryable, true);
    assert.match(model.error.recovery, /Reload/);
  });

  it('app.js re-reads on a setting event during the first load too, through these handlers', () => {
    const app = readFileSync(fileURLToPath(new URL('./app.js', import.meta.url)), 'utf8');
    assert.ok(app.includes('limits: createCoalescer(() => (state.limits.loaded || state.limits.loading ? loadLimitSettings() : null))'));
    assert.ok(app.includes('const { loadLimitSettings, editLimitDraft, saveLimits, resetLimits } = createLimitHandlers({'));
  });
});
