/** Review limits on the Settings page: projection, the typed draft, the
 *  source line, the rendered section (dom-shim.js), and the request handlers
 *  app.js uses (limits-handlers.js), with only HTTP faked. */

import assert from 'node:assert/strict';
import { afterEach, beforeEach, describe, it } from 'node:test';
import { setImmediate as settle } from 'node:timers/promises';

import { ApiClient } from './api.js';
import { createDomShim, findById } from './dom-shim.js';
import { ApiError, describeApiError } from './errors.js';
import { createLimitHandlers, emptyLimitsModel } from './limits-handlers.js';
import {
  PENDING_NOTICE, UNCONFIRMED_PENDING_NOTICE, UNVERIFIED_NOTICE, describeLimitSource, formatChars, limitDraft, parseLimitDraft, projectLimits, resetOutcome, saveOutcome,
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
/** What a DELETE answers (dashboard_web.py): the removal, and no value in effect. */
const DELETE_ACK = { max_diff_chars: null, max_diff_chars_text: null, source: 'unknown' };
/** What a GET answers when the config cannot be read and no dashboard value is set. */
const CONFIG_DOWN = () => new ApiError(503, {
  body: { error: 'config max_diff_chars unavailable: bad json', source: 'unknown', min: 10000, max: 2000000 },
});
const STORE_DOWN = () => new ApiError(503, { body: { error: 'The dashboard store could not be read; try again.' } });
const NOW = Date.parse('2026-12-15T01:00:00Z');

let previousDocument;
beforeEach(() => {
  previousDocument = globalThis.document;
  globalThis.document = createDomShim().document;
});
afterEach(() => { globalThis.document = previousDocument; });

function render(payload, { readOnly = false, draft = null, saving = null, onSave = () => {}, onReset = () => {} } = {}) {
  const model = { ...emptyLimitsModel(), limits: projectLimits(payload), draft, saving };
  return renderLimitSettings({ model, readOnly, now: NOW, onDraft: () => {}, onSave, onReset, onReload: () => {} });
}

describe('review limits projection', () => {
  it('keeps a valid answer and falls back for anything malformed', () => {
    const projected = projectLimits(DASHBOARD);
    assert.equal(projected.known, true);
    assert.equal(projected.maxDiffCharsText, '400000');
    assert.equal(projected.source, 'dashboard');
    assert.equal(projected.updatedBy, 'admin@company.example');
    const broken = projectLimits({ max_diff_chars: 'lots', source: 'elsewhere', min: -1 });
    assert.equal(broken.known, false);
    assert.equal(broken.maxDiffCharsText, null, 'no invented value');
    assert.equal(broken.min, 10000);
    assert.equal(projectLimits(null).known, false);
  });

  it('marks an answer without a value in effect as not known', () => {
    assert.equal(projectLimits({ ...CONFIG, max_diff_chars: null }).known, false);
    // An older server's fallback when its store could not be read: config value plus an error.
    assert.equal(projectLimits({ ...CONFIG, error: 'The dashboard store could not be read.' }).known, false);
    assert.equal(projectLimits({ ...CONFIG, source: 'default', error: 'store down' }).known, false);
    // A dashboard value stands even when only the config could not be read.
    assert.equal(projectLimits({ ...DASHBOARD, error: 'config max_diff_chars unavailable' }).known, true);
    assert.equal(projectLimits({ ...CONFIG, source: 'unknown' }).known, false);
    assert.equal(projectLimits({}).known, false);
  });

  it('shows a config value past 2**53, and past the largest JSON number, with its exact digits', () => {
    for (const big of ['9223372036854775807', `1${'0'.repeat(309)}`]) {
      const payload = JSON.parse(`{"max_diff_chars": ${big}, "max_diff_chars_text": "${big}", "source": "config",`
        + ` "config_max_diff_chars": ${big}, "config_max_diff_chars_text": "${big}", "min": 10000, "max": 2000000}`);
      const limits = projectLimits(payload);
      assert.equal(limits.known, true, big.length);
      assert.equal(limits.maxDiffCharsText, big);
      // Expected digits written out, not formatted by the code under test.
      const grouped = big.length === 19 ? '9,223,372,036,854,775,807' : `1${',000'.repeat(103)}`;
      const section = render(payload);
      assert.match(section.textContent, new RegExp(`at most\\s*${grouped} characters`));
      assert.equal(findById(section, 'limits-input').value, big, 'the field keeps every digit too');
    }
    // Beside a dashboard override, each row shows its own value exactly.
    const big = '9223372036854775807';
    const overridden = JSON.parse(`{"max_diff_chars": 400000, "source": "dashboard", "config_max_diff_chars": ${big},`
      + ` "config_max_diff_chars_text": "${big}", "min": 10000, "max": 2000000}`);
    const shown = render(overridden).textContent;
    assert.match(shown, /Diff one reviewer opens, at most\s*400,000 characters/);
    assert.match(shown, /Config default\s*9,223,372,036,854,775,807 characters/);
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
    // Nor is a last-known value: a change since may have replaced it.
    assert.equal(parseLimitDraft('400000', { ...saved, lastKnown: true }).unchanged, false);
  });
});

describe('review limits outcomes', () => {
  it('says saved only when the server reports that value from the dashboard', () => {
    assert.deepEqual(saveOutcome(projectLimits(DASHBOARD), 400000),
      { confirmed: true, notice: 'Limit saved. The next review attempt lets each reviewer open up to this many characters.' });
    const other = saveOutcome(projectLimits({ ...DASHBOARD, max_diff_chars: 500000, error: 'config max_diff_chars unavailable' }), 400000);
    assert.equal(other.confirmed, false);
    assert.match(other.notice, /^The server did not confirm the new limit; in effect: 500,000 characters, set on this dashboard by admin@company\.example\./);
    assert.match(other.notice, /config max_diff_chars unavailable/);
    assert.deepEqual(resetOutcome(projectLimits(CONFIG)),
      { confirmed: true, notice: 'Dashboard limit removed. The service is back on its config value.' });
    assert.equal(resetOutcome(projectLimits(DASHBOARD)).confirmed, false);
    assert.match(resetOutcome(projectLimits(DASHBOARD)).notice, /still reports the dashboard limit/);
  });

  it('needs both the dashboard source and the requested number to say saved', () => {
    // The config reporting the requested number, and another admin's value on the dashboard.
    assert.equal(saveOutcome(projectLimits({ ...CONFIG, max_diff_chars: 400000 }), 400000).confirmed, false);
    assert.equal(saveOutcome(projectLimits({ ...DASHBOARD, max_diff_chars: 500000 }), 400000).confirmed, false);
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
 *  the session error handling of app.js (errors.js), and a render that rebuilds the
 *  section as app.js does. */
/** `abortRejects: false`: an aborted request still answers (as one already on its way would),
 *  to show that a superseded read's answer is ignored anyway. */
function harness(initial = null, { clockCoalescer = false, abortRejects = true, api: supplied = null } = {}) {
  const calls = [];
  const api = supplied || {};
  for (const method of supplied ? [] : ['reviewLimits', 'putReviewLimits', 'deleteReviewLimits']) {
    api[method] = (...args) => new Promise((resolve, reject) => {
      calls.push({ method, args, resolve, reject });
      // Like fetch: an aborted request rejects (ApiClient turns that into status 0).
      const signal = args[0] && args[0].signal;
      if (signal && abortRejects) {
        signal.addEventListener('abort', () => reject(new ApiError(0, { message: 'aborted', code: 'network' })));
      }
    });
  }
  const model = emptyLimitsModel();
  if (initial) model.limits = projectLimits(initial);
  let tree = null;
  // As app.js: every error reaches session handling; a signed-out one assigns nothing.
  const sessionErrors = [];
  // The read deadline's timers (and, with clockCoalescer, the refresher's), on a clock the
  // test moves (advance, in ms).
  const pending = new Map();
  let nextTimer = 0;
  let now = 0;
  const timers = {
    setTimeout: (fn, ms) => { nextTimer += 1; pending.set(nextTimer, { fn, at: now + ms }); return nextTimer; },
    clearTimeout: (handle) => { pending.delete(handle); },
  };
  const handlers = createLimitHandlers({
    getModel: () => model, api, render,
    // The refresher's timer runs at once, or (clockCoalescer) on the test's clock.
    coalescer: clockCoalescer
      ? { setTimeoutImpl: timers.setTimeout, clearTimeoutImpl: timers.clearTimeout }
      : { setTimeoutImpl: (fn) => { fn(); return 1; }, clearTimeoutImpl: () => {} },
    timers,
    handleError: (error, assign) => {
      sessionErrors.push(error);
      const described = describeApiError(error);
      if (!described.signedOut) assign(described);
    },
  });
  function render() {
    tree = renderLimitSettings({
      model, now: NOW, onDraft: handlers.editLimitDraft, onSave: handlers.saveLimits,
      onReset: handlers.resetLimits, onReload: handlers.loadLimitSettings,
    });
  }
  render();
  const advance = (ms) => {
    now += ms;
    for (const [handle, timer] of [...pending]) {
      if (timer.at <= now) { pending.delete(handle); timer.fn(); }
    }
  };
  return {
    named: (method) => calls.filter((call) => call.method === method), model, handlers, sessionErrors, advance,
    timersPending: () => pending.size, tree: () => tree,
  };
}

const typeInto = (section, value) => {
  const input = findById(section, 'limits-input');
  input.value = value;
  input.dispatchEvent(new Event('input'));
};
const submit = (section) => {
  const form = section.childNodes.find((node) => node.tagName === 'FORM');
  form.dispatchEvent(Object.assign(new Event('submit'), { preventDefault() {} }));
};
const clickReload = (section) => [...section.childNodes].flatMap((node) => node.childNodes || [])
  .find((node) => node.tagName === 'BUTTON' && node.textContent === 'Reload').dispatchEvent(new Event('click'));
const typeAndSubmit = (section, value) => {
  typeInto(section, value);
  submit(section);
};

describe('review limits handlers', () => {
  it('a setting event during the first load reads once more after it, and the newer value wins', async () => {
    const { named, model, handlers } = harness();
    handlers.loadLimitSettings();
    // app.js schedules this very refresher (`refreshers.limits`) on a setting event.
    handlers.refresher.schedule();
    assert.equal(named('reviewLimits').length, 1, 'one ordinary read at a time');
    named('reviewLimits')[0].resolve(DASHBOARD);
    await settle();
    assert.equal(named('reviewLimits').length, 2, 'the change the event announced is read');
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(model.limits.maxDiffCharsText, '500000');
  });
  it('a setting event before the section was ever opened reads nothing', () => {
    const { named, handlers } = harness();
    handlers.refresher.schedule();
    assert.equal(named('reviewLimits').length, 0);
  });

  it('a setting event after a failed first read reads again', async () => {
    const { named, model, handlers } = harness();
    handlers.loadLimitSettings();
    named('reviewLimits')[0].reject(STORE_DOWN());
    await settle();
    handlers.refresher.schedule(); // the store is back and another admin saved
    named('reviewLimits')[1].resolve(DASHBOARD);
    await settle();
    assert.equal(model.limits.maxDiffCharsText, '400000');
    assert.equal(model.error, null);
  });

  it('a 503 on the first load shows a retryable error and no value or form, and Reload reads again', async () => {
    const { named, handlers, tree } = harness();
    handlers.loadLimitSettings();
    named('reviewLimits')[0].reject(STORE_DOWN());
    await settle();
    let section = tree();
    assert.match(section.textContent, /store could not be read/);
    assert.doesNotMatch(section.textContent, /\d characters/, 'no value, not even a fallback');
    assert.equal(findById(section, 'limits-input'), null);
    clickReload(section);
    named('reviewLimits')[1].resolve(CONFIG);
    await settle();
    section = tree();
    assert.match(section.textContent, /180,000 characters/);
    assert.ok(findById(section, 'limits-input'));
  });

  it('drops a read that started before a save answered; the read after it settles the save', async () => {
    const { named, model, handlers, timersPending, tree } = harness(DASHBOARD, { abortRejects: false });
    handlers.loadLimitSettings();
    handlers.loadLimitSettings(); // a reload queued behind it: the read after the save covers it
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(model.notice, PENDING_NOTICE.save, 'acknowledged, not yet "in effect"');
    // On screen: still reading which limit applies, the earlier count marked last known.
    assert.match(tree().textContent, /Reading which limit the next review uses/);
    assert.doesNotMatch(tree().textContent, /The next review attempt reads up to/);
    assert.match(tree().textContent, /at most\s*400,000 characters \(last known\)/);
    assert.equal(named('reviewLimits').length, 2, 'the read after the save does not wait for the older one');
    assert.equal(timersPending(), 2, 'each read has its deadline');
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 500000 }); // the read after the save
    await settle();
    assert.equal(model.saving, null, 'settled without waiting for the older read');
    assert.equal(model.limits.maxDiffCharsText, '500000');
    assert.match(model.notice, /^Limit saved/);
    assert.equal(model.draft, null, 'confirmed: the field follows the server');
    assert.equal(limitDraft(model), '500000');
    assert.equal(named('reviewLimits')[0].args[0].signal.aborted, true, 'the older read was aborted');
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 450000 }); // its late answer arrives all the same
    await settle();
    assert.equal(model.limits.maxDiffCharsText, '500000', 'the older read is not applied');
    assert.equal(named('reviewLimits').length, 2);
    assert.equal(timersPending(), 0, 'deadlines are cleared once the reads end');
  });

  it('a save answer does not replace a newer value this tab already read', async () => {
    // A's PUT lands, B overwrites it, A's tab reads B's value, then A's answer arrives.
    const { named, model, handlers, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    handlers.loadLimitSettings();
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 600000 });
    await settle();
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 }); // acknowledges A's own write
    await settle();
    assert.equal(model.limits.maxDiffCharsText, '600000', 'the acknowledgement is not a read');
    assert.equal(model.draft, '500000');
    // The read after the answer fails: what stays is the newest value read, marked last known.
    named('reviewLimits')[1].reject(STORE_DOWN());
    await settle();
    assert.equal(model.limits.maxDiffCharsText, '600000');
    assert.equal(model.limits.lastKnown, true);
  });

  it('typing then submitting saves the typed value (no render in between)', () => {
    const { named, handlers, tree } = harness(DASHBOARD);
    const section = tree();
    const input = findById(section, 'limits-input');
    typeInto(section, '500,000');
    // Typing patched the live form in place: same section, same input, button relabelled.
    assert.equal(tree(), section);
    assert.equal(findById(tree(), 'limits-input'), input);
    const button = findById(tree(), 'limits-save');
    assert.equal(button.disabled, false);
    assert.equal(button.textContent, 'Save limit');
    submit(tree());
    assert.equal(named('putReviewLimits').length, 1);
    assert.deepEqual(named('putReviewLimits')[0].args, [{ max_diff_chars: 500000 }, { acknowledgement: true }]);
    // A second submit while the save is in flight sends nothing.
    handlers.saveLimits();
    assert.equal(named('putReviewLimits').length, 1);
  });

  it('keeps the form busy from the answer until the read after it, so nothing acts on the old value', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    findById(tree(), 'limits-reset').dispatchEvent(new Event('click'));
    named('deleteReviewLimits')[0].resolve(DELETE_ACK);
    await settle();
    assert.equal(model.saving, 'reset');
    assert.equal(model.notice, PENDING_NOTICE.reset);
    assert.match(tree().textContent, /400,000 characters \(last known\)/, 'the value from before the reset is not current');
    assert.equal(findById(tree(), 'limits-reset').disabled, true, 'a second reset cannot hit an override not yet shown');
    assert.equal(findById(tree(), 'limits-save').disabled, true);
    handlers.resetLimits();
    handlers.saveLimits();
    assert.equal(named('deleteReviewLimits').length + named('putReviewLimits').length, 1);
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 700000 }); // another admin's override
    await settle();
    assert.equal(model.saving, null);
    assert.match(findById(tree(), 'limits-reset').textContent, /Use config/);
    assert.equal(findById(tree(), 'limits-reset').disabled, false);
  });

  it('an edit typed after a failed read is kept when a reload confirms the earlier save', async () => {
    const { named, model, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    const readonly = () => findById(tree(), 'limits-input').getAttribute('readonly');
    assert.equal(readonly(), '', 'read-only while the PUT is in flight');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(readonly(), '', 'still read-only while the read after it runs');
    named('reviewLimits')[0].reject(STORE_DOWN()); // the form is free again, the field editable
    await settle();
    assert.equal(readonly(), null);
    let section = tree();
    typeInto(section, '550000');
    clickReload(section);
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    section = tree();
    assert.equal(findById(section, 'limits-input').value, '550000');
    assert.equal(model.notice, null, 'the old save notice does not come back over the new edit');
  });

  it('shows a config that could not be read beside a dashboard override as such, not as a number', () => {
    const shown = render({ ...DASHBOARD, config_max_diff_chars: null, config_max_diff_chars_text: null }).textContent;
    assert.match(shown, /Config default\s*could not be read/);
    assert.doesNotMatch(shown, /180,000/);
  });

  it('a reset whose read fails keeps saying it removed the limit, and a later read reports what followed', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    handlers.editLimitDraft('450000');
    findById(tree(), 'limits-reset').dispatchEvent(new Event('click'));
    named('deleteReviewLimits')[0].resolve(DELETE_ACK);
    await settle();
    // The removal landed: acknowledged, with no value named, on screen too.
    assert.equal(model.notice, PENDING_NOTICE.reset);
    assert.match(tree().textContent, /Dashboard limit removed. Reading which limit the next review uses/);
    assert.doesNotMatch(model.notice, /\d/);
    named('reviewLimits')[0].reject(STORE_DOWN());
    await settle();
    assert.equal(model.draft, '450000');
    assert.equal(model.notice, UNVERIFIED_NOTICE.reset, 'the removal is still said');
    // Another admin adds an override; the next read reports the reset as replaced, not as never done.
    handlers.loadLimitSettings();
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 700000 });
    await settle();
    assert.match(model.notice, /^The dashboard limit was removed, but another value is in effect now: 700,000 characters/);
  });

  it('a reset whose read failed waits for a fresh read before Use config acts again; Save stays on', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    findById(tree(), 'limits-reset').dispatchEvent(new Event('click'));
    named('deleteReviewLimits')[0].resolve(DELETE_ACK);
    await settle();
    named('reviewLimits')[0].reject(STORE_DOWN());
    await settle();
    let section = tree();
    assert.equal(model.saving, null);
    assert.equal(findById(section, 'limits-reset').disabled, true, 'the override shown may be gone or replaced');
    handlers.resetLimits();
    assert.equal(named('deleteReviewLimits').length, 1);
    typeInto(section, '400000');
    const save = findById(section, 'limits-save');
    assert.equal(save.textContent, 'Save limit');
    assert.equal(save.disabled, false);
    submit(section);
    assert.deepEqual(named('putReviewLimits')[0].args, [{ max_diff_chars: 400000 }, { acknowledgement: true }]);
    named('putReviewLimits')[0].reject(STORE_DOWN());
    await settle();
    handlers.loadLimitSettings(); // Reload
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 700000 });
    await settle();
    section = tree();
    assert.equal(findById(section, 'limits-reset').disabled, false);
  });

  it('a reset settled by another admin\'s override is retired, so a later reset elsewhere keeps the draft', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    handlers.editLimitDraft('450000');
    findById(tree(), 'limits-reset').dispatchEvent(new Event('click'));
    named('deleteReviewLimits')[0].resolve(DELETE_ACK);
    await settle();
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 700000 }); // replaced by another admin
    await settle();
    assert.equal(model.draft, '450000');
    assert.equal(model.limits.maxDiffCharsText, '700000');
    assert.doesNotMatch(model.notice, /back on its config value/);
    assert.match(model.notice, /^The dashboard limit was removed, but another value is in effect now: 700,000 characters/);
    handlers.refresher.schedule(); // another admin resets later
    named('reviewLimits')[1].resolve(CONFIG);
    await settle();
    assert.equal(model.draft, '450000', 'a reset this tab did not make does not clear its draft');
  });

  it('a mismatched write answer names no value until the read after it', async () => {
    const { named, model, tree } = harness(CONFIG);
    typeAndSubmit(tree(), '400000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(model.notice, UNCONFIRMED_PENDING_NOTICE);
    assert.doesNotMatch(model.notice, /\d/);
    assert.match(tree().textContent, /180,000 characters \(last known\)/);
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.match(model.notice, /^The server did not confirm the new limit; in effect: 500,000 characters/);
    assert.equal(model.limits.maxDiffCharsText, '500000');
    assert.equal(findById(tree(), 'limits-input').value, '400000', 'kept for another try');
  });

  it('a refresh that fails after a confirmed save drops the success notice and the Saved label', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.match(model.notice, /^Limit saved. The next review attempt/);
    assert.equal(findById(tree(), 'limits-save').textContent, 'Saved');
    handlers.refresher.schedule();
    named('reviewLimits')[1].reject(STORE_DOWN());
    await settle();
    const section = tree();
    assert.match(section.textContent, /500,000 characters \(last known\)/);
    assert.equal(model.notice, null, 'a settled save says nothing over a value it cannot vouch for');
    assert.equal(findById(section, 'limits-save').textContent, 'Save limit');
    // The field filled in the last-known value by itself: not saved blind.
    assert.equal(findById(section, 'limits-save').disabled, true);
    handlers.saveLimits();
    assert.equal(named('putReviewLimits').length, 1);
    // Typed by the admin (even the same number), it can be saved.
    typeInto(section, '500000');
    assert.equal(findById(section, 'limits-save').disabled, false);
    submit(section);
    assert.deepEqual(named('putReviewLimits')[1].args, [{ max_diff_chars: 500000 }, { acknowledgement: true }]);
  });

  it('a settled notice goes when another admin writes, even the same value', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    const bob = { ...DASHBOARD, max_diff_chars: 600000, updated_by: 'bob@company.example', updated_at: '2026-12-15T00:10:00+00:00' };
    named('reviewLimits')[0].resolve(bob);
    await settle();
    assert.equal(model.limits.maxDiffCharsText, '600000');
    assert.match(model.notice, /^Your limit was saved, but another value is in effect now: 600,000 characters/);
    assert.match(model.notice, /600,000 characters, set on this dashboard by bob@company\.example/);
    assert.equal(model.draft, '500000', 'not in effect: kept for another try');
    handlers.refresher.schedule(); // Carol saves 600,000 too
    named('reviewLimits')[1].resolve({ ...bob, updated_by: 'carol@company.example' }); // same value, same time
    await settle();
    assert.equal(model.notice, null, 'the notice named Bob; the Source row now names Carol');
    assert.match(tree().textContent, /Source\s*set on this dashboard by carol@company\.example/);
  });

  it('a refresh that fails marks the value shown as last known, keeps the draft and drops the notice', async () => {
    const { named, model, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '450000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 450000 });
    await settle();
    assert.equal(model.notice, PENDING_NOTICE.save);
    named('reviewLimits')[0].reject(STORE_DOWN()); // the read after the save fails
    await settle();
    assert.equal(model.limits.lastKnown, true);
    assert.match(tree().textContent, /400,000 characters \(last known\)/);
    // The write landed: that is still said, with no value in effect named, and a warning
    // not to save again before a reload.
    assert.equal(model.notice, UNVERIFIED_NOTICE.save);
    assert.doesNotMatch(model.notice, /\d/);
    assert.match(model.notice, /Reload to check it before saving again/);
    assert.match(model.error.detail, /store could not be read/);
    assert.equal(model.draft, '450000');
    // The draft is a save that landed: it is not resent before a reload or a new edit.
    const section = tree();
    assert.equal(findById(section, 'limits-save').disabled, true);
    submit(section);
    assert.equal(named('putReviewLimits').length, 1, 'no replay of the landed save');
    assert.match(section.textContent, /Config default\s*180,000 characters \(last known\)/);
    assert.ok(!findById(section, 'limits-notice').hidden);
    typeInto(section, '450000'); // edited again (even to the same number): the admin's call
    assert.equal(findById(section, 'limits-notice').hidden, true, 'the reload warning goes with the edit, in place');
    assert.equal(findById(section, 'limits-save').disabled, false);
    submit(section);
    assert.deepEqual(named('putReviewLimits')[1].args, [{ max_diff_chars: 450000 }, { acknowledgement: true }]);
  });

  it('a landed save whose outcome a read showed can be sent again after a later failed read', async () => {
    const { named, handlers, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 600000 }); // replaced, and shown
    await settle();
    handlers.refresher.schedule();
    named('reviewLimits')[1].reject(STORE_DOWN());
    await settle();
    // The admin saw what became of it: sending the kept draft again is a decision, not a replay.
    submit(tree());
    assert.deepEqual(named('putReviewLimits')[1].args, [{ max_diff_chars: 500000 }, { acknowledgement: true }]);
  });

  it('a refresh that shows the same write keeps the settled notice', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    const saved = { ...DASHBOARD, max_diff_chars: 500000 };
    named('putReviewLimits')[0].resolve(saved);
    await settle();
    named('reviewLimits')[0].resolve(saved);
    await settle();
    handlers.refresher.schedule(); // this save's own setting event, arriving late
    named('reviewLimits')[1].resolve(saved);
    await settle();
    assert.match(model.notice, /^Limit saved. The next review attempt/);
    assert.match(tree().textContent, /Limit saved. The next review attempt/);
  });

  it('a save answered "unknown" or unreadably is not acknowledged, and its draft is not resent blind', async () => {
    // Unknown, unreadable, or with counts that disagree (400,000 as a number, 500,000 as digits).
    for (const answer of [{ source: 'unknown' }, {}, { ...DASHBOARD, max_diff_chars: 400000, max_diff_chars_text: '500000' }]) {
      const { named, model, tree } = harness(DASHBOARD);
      typeAndSubmit(tree(), '500000');
      named('putReviewLimits')[0].resolve(answer);
      await settle();
      assert.equal(model.notice, UNCONFIRMED_PENDING_NOTICE, JSON.stringify(answer));
      named('reviewLimits')[0].reject(STORE_DOWN());
      await settle();
      assert.equal(model.notice, null, 'nothing says it was saved');
      const section = tree();
      assert.equal(findById(section, 'limits-save').disabled, true, 'it may have been written: no blind resend');
      submit(section);
      assert.equal(named('putReviewLimits').length, 1);
      typeInto(section, '500000');
      submit(section);
      assert.equal(named('putReviewLimits').length, 2, 'an edit makes it the admin\'s call');
    }
  });

  it('with the config unreadable and nothing set, the first load offers a blank form to set a value', async () => {
    const { named, handlers, tree } = harness();
    handlers.loadLimitSettings();
    named('reviewLimits')[0].reject(CONFIG_DOWN());
    await settle();
    const section = tree();
    assert.match(section.textContent, /at most\s*not known/);
    assert.match(section.textContent, /config\/reviewer\.json could not be read/);
    assert.equal(findById(section, 'limits-input').value, '');
    assert.equal(findById(section, 'limits-reset'), null, 'nothing to hand back');
    typeAndSubmit(section, '400000');
    assert.deepEqual(named('putReviewLimits')[0].args, [{ max_diff_chars: 400000 }, { acknowledgement: true }]);
    // Saved: from the answer on, the page no longer says no dashboard value is set.
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, config_max_diff_chars: null });
    await settle();
    assert.match(tree().textContent, /Source\s*could not be confirmed/, 'while the read after the save runs');
    named('reviewLimits')[1].reject(new ApiError(503, { body: { error: 'still unreadable' } }));
    await settle();
    assert.match(tree().textContent, /Source\s*could not be confirmed/);
    assert.doesNotMatch(tree().textContent, /no dashboard value is set/);
  });

  it('a read after a save that takes 20 s is given up: the form is free, unverified, and a reload decides', async () => {
    const { named, model, handlers, advance, timersPending, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    advance(19999);
    assert.equal(model.saving, 'save', 'still waiting just before 20 s');
    advance(1);
    await settle();
    assert.equal(named('reviewLimits')[0].args[0].signal.aborted, true, 'the stalled read is aborted');
    assert.equal(model.saving, null);
    assert.equal(named('putReviewLimits').length, 1, 'the write is not sent again');
    assert.equal(model.notice, UNVERIFIED_NOTICE.save);
    assert.match(model.error.title, /taking long/);
    assert.match(tree().textContent, /400,000 characters \(last known\)/);
    assert.equal(findById(tree(), 'limits-save').disabled, true, 'the landed draft is not resent');
    handlers.loadLimitSettings(); // Reload
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(model.error, null);
    assert.match(model.notice, /^Limit saved. The next review attempt/);
    assert.equal(timersPending(), 0);
  });
  it('an older server\'s fallback after a save is not a read: last known, no resend, a later read decides', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    named('reviewLimits')[0].resolve({ ...CONFIG, error: 'The dashboard store could not be read, so nothing was changed; try again.' });
    await settle();
    assert.equal(model.limits.lastKnown, true);
    assert.equal(model.limits.maxDiffCharsText, '400000', 'not the 180,000 fallback');
    assert.equal(findById(tree(), 'limits-save').disabled, true);
    handlers.loadLimitSettings(); // Reload
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 600000 });
    await settle();
    assert.match(model.notice, /^Your limit was saved, but another value is in effect now: 600,000 characters/);
  });

  it('a read that finds no dashboard value with the config unreadable settles a pending save', async () => {
    const { named, model, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    // Another admin removed it, and the config cannot be read: no count is known, but there
    // is no override either.
    named('reviewLimits')[0].reject(CONFIG_DOWN());
    await settle();
    assert.equal(model.change, null, 'settled');
    assert.match(model.notice, /^Your limit was saved, but it is no longer set; in effect: no dashboard value is set, and the config could not be read/);
    assert.match(tree().textContent, /at most\s*not known/);
    assert.equal(model.draft, '500000');
    assert.equal(findById(tree(), 'limits-save').disabled, false, 'the kept draft can be sent again');
  });

  it('after a verification read is given up, a newer save waits for its own read', async () => {
    const { named, model, handlers, advance, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    advance(20000); // A's read is given up: the form is free again
    await settle();
    typeAndSubmit(tree(), '550000'); // save B
    assert.equal(model.saving, 'save', 'B is still in flight');
    handlers.saveLimits();
    handlers.resetLimits();
    assert.equal(named('putReviewLimits').length + named('deleteReviewLimits').length, 2);
    named('putReviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 550000 });
    await settle();
    assert.equal(model.saving, 'save', 'busy until B\'s own read answers');
    assert.equal(named('reviewLimits').length, 2, 'B\'s fresh read');
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 550000 });
    await settle();
    assert.equal(model.saving, null);
    assert.equal(model.limits.maxDiffCharsText, '550000');
    assert.match(model.notice, /^Limit saved. The next review attempt/);
  });
  it('a reset confirmed by a read that cannot name the config value keeps the typed draft', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    handlers.editLimitDraft('450000');
    findById(tree(), 'limits-reset').dispatchEvent(new Event('click'));
    named('deleteReviewLimits')[0].resolve(DELETE_ACK);
    await settle();
    named('reviewLimits')[0].reject(CONFIG_DOWN());
    await settle();
    assert.equal(model.saving, null, 'the form is free');
    assert.equal(model.draft, '450000');
    assert.equal(findById(tree(), 'limits-input').value, '450000');
    assert.match(model.notice, /^Dashboard limit removed. The config could not be read/);
    assert.doesNotMatch(model.notice, /back on its config value/);
    // Settled: another admin's later override clears the notice instead of re-judging the reset.
    handlers.refresher.schedule();
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 700000 });
    await settle();
    assert.equal(model.notice, null);
  });

  it('a failed save keeps its error through a failed refresh and the reload after it', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    handlers.loadLimitSettings(); // a background refresh
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].reject(new ApiError(403, { body: { error: 'invalid CSRF token' } }));
    await settle();
    named('reviewLimits')[0].reject(STORE_DOWN());
    await settle();
    assert.match(model.actionError.detail, /invalid CSRF token/);
    assert.match(model.error.detail, /store could not be read/);
    clickReload(tree());
    named('reviewLimits')[1].resolve(DASHBOARD);
    await settle();
    assert.equal(model.error, null);
    assert.match(model.actionError.detail, /invalid CSRF token/, 'still says why the draft was not saved');
    assert.match(tree().textContent, /invalid CSRF token/);
    assert.equal(model.draft, '500000', 'and keeps the draft');
  });

  it('Reload stays on screen while a retry after a stalled verification is pending', async () => {
    const { named, advance, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    advance(20000);
    await settle();
    clickReload(tree()); // the retry stalls too
    assert.equal(named('reviewLimits').length, 2);
    assert.doesNotThrow(() => clickReload(tree()), 'Reload is still there');
    assert.equal(named('reviewLimits').length, 2, 'a second click waits for the retry in flight');
    advance(20000); // the retry is given up too; the click asked meanwhile reads then
    await settle();
    assert.equal(named('reviewLimits').length, 3);
  });
  it('a config that becomes unreadable keeps the config count shown before, as last known', async () => {
    const { named, model, handlers, tree } = harness(CONFIG);
    handlers.loadLimitSettings();
    named('reviewLimits')[0].reject(CONFIG_DOWN());
    await settle();
    const section = tree();
    assert.match(section.textContent, /at most\s*180,000 characters \(last known\)/);
    assert.match(section.textContent, /Source\s*config\/reviewer\.json could not be read, and no dashboard value is set/);
    assert.equal(findById(section, 'limits-save').disabled, true, 'not saved blind');
    typeInto(section, '180000');
    assert.equal(findById(section, 'limits-save').disabled, false);
    assert.equal(model.limits.noOverride, true);
  });

  it('Reload while a read stalls reads once after it, and a read past 20 s is given up', async () => {
    const { named, model, handlers, advance } = harness(DASHBOARD);
    handlers.loadLimitSettings();
    handlers.loadLimitSettings(); // Reload, twice, while the first read stalls
    handlers.loadLimitSettings();
    assert.equal(named('reviewLimits').length, 1, 'at most one ordinary read at a time');
    advance(20000);
    await settle();
    assert.equal(named('reviewLimits')[0].args[0].signal.aborted, true);
    assert.match(model.error.title, /taking long/);
    assert.equal(named('reviewLimits').length, 2, 'the reloads asked meanwhile read once');
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(model.limits.maxDiffCharsText, '500000');
    assert.equal(model.error, null);
  });
  it('coming back to Settings keeps a read error and reads again what could not be confirmed', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    handlers.loadLimitSettings(); // a refresh that fails
    named('reviewLimits')[0].reject(STORE_DOWN());
    await settle();
    assert.equal(model.limits.lastKnown, true);
    handlers.enterLimitSettings(); // away and back
    assert.match(model.error.detail, /store could not be read/, 'Reload is still offered');
    assert.equal(named('reviewLimits').length, 2, 'and the unconfirmed value is read again');
    named('reviewLimits')[1].resolve(DASHBOARD);
    await settle();
    assert.equal(findById(tree(), 'limits-reset').disabled, false, 'Use config is back once a read confirms');
    handlers.enterLimitSettings(); // nothing to confirm now
    assert.equal(named('reviewLimits').length, 2);
  });

  it('a second setting event while the first one\'s read stalls reads once after it, within 20 s', async () => {
    const { named, model, handlers, advance } = harness(DASHBOARD, { clockCoalescer: true });
    handlers.loadLimitSettings();
    named('reviewLimits')[0].resolve(DASHBOARD);
    await settle();
    handlers.refresher.schedule(); // event 1
    advance(350);
    await settle();
    assert.equal(named('reviewLimits').length, 2);
    handlers.refresher.schedule(); // event 2, in its own window, while event 1's read stalls
    advance(350);
    await settle();
    assert.equal(named('reviewLimits').length, 2, 'queued behind the read in flight, not piled on');
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(named('reviewLimits').length, 3, 'event 2 is read right after');
    named('reviewLimits')[2].resolve({ ...DASHBOARD, max_diff_chars: 600000 });
    await settle();
    assert.equal(model.limits.maxDiffCharsText, '600000');
  });
  it('a save whose answer was lost: the read that follows shows what is in effect and clears the error', async () => {
    const { named, model, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].reject(new ApiError(0, { message: 'network request failed', code: 'network' }));
    await settle();
    assert.match(model.actionError.title, /Cannot reach/);
    clickReload(tree()); // the read it started is in flight: queued, nothing written again
    assert.equal(named('reviewLimits').length, 1);
    assert.equal(named('putReviewLimits').length, 1);
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 }); // it did land
    await settle();
    assert.equal(model.actionError, null, '"cannot reach the server" no longer holds');
    assert.equal(model.notice, null, 'nothing is claimed about the write');
    assert.equal(model.draft, '500000');
    assert.equal(findById(tree(), 'limits-save').textContent, 'Saved', 'the value in effect is the draft');
  });

  it('a save whose answer was lost is not resent blind before a read shows what is in effect', async () => {
    const { named, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].reject(new ApiError(0, { message: 'network request failed', code: 'network' }));
    await settle();
    let section = tree();
    assert.equal(findById(section, 'limits-save').disabled, true, 'its read is pending');
    submit(section);
    named('reviewLimits')[0].reject(STORE_DOWN()); // and fails
    await settle();
    section = tree();
    assert.equal(findById(section, 'limits-save').disabled, true, 'still nothing read since');
    submit(section);
    assert.equal(named('putReviewLimits').length, 1, 'no blind resend');
    typeInto(section, '500000'); // typed again: the admin's call
    assert.equal(findById(section, 'limits-save').disabled, false);
    submit(section);
    assert.equal(named('putReviewLimits').length, 2);
  });

  it('a gateway 504 is treated like a lost answer: a read follows and settles the error', async () => {
    const { named, model, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].reject(new ApiError(504, { body: { error: 'gateway timeout' } }));
    await settle();
    assert.equal(named('reviewLimits').length, 1, 'a read follows');
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 }); // it landed after the gateway gave up
    await settle();
    assert.equal(model.actionError, null);
    assert.equal(findById(tree(), 'limits-save').textContent, 'Saved');
  });

  it('a later save that answers starts over: the lost one no longer judges its read', async () => {
    const { named, model, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].reject(new ApiError(0, { message: 'network request failed', code: 'network' }));
    await settle();
    typeAndSubmit(tree(), '550000'); // tried again, differently, while the read it started is in flight
    named('putReviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 550000 });
    await settle();
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 550000 });
    await settle();
    assert.equal(model.actionError, null, 'not "not confirmed" for the 500,000 that was replaced');
    assert.match(model.notice, /^Limit saved. The next review attempt/);
  });

  it('a save whose answer was lost keeps being checked until a read shows it', async () => {
    const { named, model, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].reject(new ApiError(0, { message: 'network request failed', code: 'network' }));
    await settle();
    named('reviewLimits')[0].resolve(DASHBOARD); // still being written: the old value
    await settle();
    assert.equal(model.notice, null, 'nothing is claimed');
    assert.equal(model.actionError.title, 'The change was not confirmed', 'its outcome is unknown, and said so');
    assert.match(model.actionError.detail, /may still take effect/);
    assert.equal(model.draft, '500000');
    assert.match(tree().textContent, /at most\s*400,000 characters/);
    assert.equal(findById(tree(), 'limits-save').disabled, false, 'a read was shown: saving again is the admin\'s call');
    clickReload(tree()); // it has landed since
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(model.actionError, null, 'no stale "may still take effect" beside Saved');
    assert.equal(findById(tree(), 'limits-save').textContent, 'Saved');
  });

  it('a lost save from the blank form, read back with no value known: not confirmed, no value claimed', async () => {
    const { named, model, handlers, tree } = harness();
    handlers.loadLimitSettings();
    named('reviewLimits')[0].reject(CONFIG_DOWN());
    await settle();
    typeAndSubmit(tree(), '400000');
    named('putReviewLimits')[0].reject(new ApiError(0, { message: 'network request failed', code: 'network' }));
    await settle();
    named('reviewLimits')[1].reject(CONFIG_DOWN());
    await settle();
    const shown = tree().textContent;
    assert.equal(model.actionError.title, 'The change was not confirmed');
    assert.match(shown, /at most\s*not known/);
    assert.doesNotMatch(shown, /in effect now is shown/);
  });

  it('a reset whose answer was lost: Use config waits for the read', async () => {
    const { named, tree } = harness(DASHBOARD);
    findById(tree(), 'limits-reset').dispatchEvent(new Event('click'));
    named('deleteReviewLimits')[0].reject(new ApiError(0, { message: 'network request failed', code: 'network' }));
    await settle();
    assert.equal(findById(tree(), 'limits-reset').disabled, true, 'the override shown may be gone or replaced');
    assert.match(tree().textContent, /400,000 characters \(last known\)/);
    named('reviewLimits')[0].resolve(DASHBOARD);
    await settle();
    assert.equal(findById(tree(), 'limits-reset').disabled, false);
  });

  it('a verification read whose counts disagree does not confirm a save', async () => {
    const { named, model, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 0, max_diff_chars_text: '500000' });
    await settle();
    assert.equal(model.notice, UNVERIFIED_NOTICE.save, 'not "the next review attempt reads up to…"');
    assert.equal(model.draft, '500000');
    assert.equal(model.limits.lastKnown, true);
    // Above the safe-integer range the number must still be what the digits read as.
    assert.equal(projectLimits({ ...DASHBOARD, max_diff_chars: 9007199254740992, max_diff_chars_text: '500000' }).known, false);
    assert.equal(projectLimits(JSON.parse('{"max_diff_chars": 9223372036854775807, "max_diff_chars_text": "9223372036854775807", "source": "config"}')).known, true);
  });

  it('a reset whose answer was lost, read back still showing the override: not confirmed', async () => {
    const { named, model, tree } = harness(DASHBOARD);
    findById(tree(), 'limits-reset').dispatchEvent(new Event('click'));
    named('deleteReviewLimits')[0].reject(new ApiError(0, { message: 'network request failed', code: 'network' }));
    await settle();
    named('reviewLimits')[0].resolve(DASHBOARD);
    await settle();
    assert.equal(model.actionError.title, 'The change was not confirmed');
    assert.equal(model.notice, null);
  });

  it('a reset whose answer was lost, read back with the config unreadable: no claim, draft kept', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    handlers.editLimitDraft('450000');
    findById(tree(), 'limits-reset').dispatchEvent(new Event('click'));
    named('deleteReviewLimits')[0].reject(new ApiError(0, { message: 'network request failed', code: 'network' }));
    await settle();
    named('reviewLimits')[0].reject(CONFIG_DOWN()); // no override now, and the config unreadable
    await settle();
    assert.equal(model.actionError, null, 'the server answered: "cannot reach" no longer holds');
    assert.match(model.error.detail, /config max_diff_chars unavailable/, 'the config error stays, with Reload');
    assert.equal(model.notice, null, 'nothing says this tab removed it');
    assert.equal(model.draft, '450000');
  });

  it('a reset answered with anything but the server\'s acknowledgement is not called a removal', async () => {
    const { max_diff_chars: _count, ...noCount } = DELETE_ACK;
    const { max_diff_chars_text: _text, ...noText } = DELETE_ACK;
    for (const answer of [noCount, noText, { ...DELETE_ACK, error: 'upstream unavailable' }]) {
      const { named, model, tree } = harness(DASHBOARD);
      findById(tree(), 'limits-reset').dispatchEvent(new Event('click'));
      named('deleteReviewLimits')[0].resolve(answer);
      await settle();
      assert.equal(model.notice, UNCONFIRMED_PENDING_NOTICE, JSON.stringify(answer));
      named('reviewLimits')[0].reject(STORE_DOWN());
      await settle();
      assert.equal(model.notice, null, `nothing says the limit was removed: ${JSON.stringify(answer)}`);
    }
  });
  it('a save the override for which was removed since says so, even when the number is the same', async () => {
    const { named, model, tree } = harness({ ...CONFIG, max_diff_chars: 400000, config_max_diff_chars: 400000 });
    typeAndSubmit(tree(), '400000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 400000 });
    await settle();
    named('reviewLimits')[0].resolve({ ...CONFIG, max_diff_chars: 400000, config_max_diff_chars: 400000 });
    await settle();
    assert.match(model.notice, /^Your limit was saved, but it is no longer set; in effect: 400,000 characters, from config\/reviewer\.json/);
    assert.doesNotMatch(model.notice, /another value/);
  });

  it('the write\'s own setting event waits behind its verification read; the write\'s 20 s bound the wait', async () => {
    const { named, model, handlers, advance, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    advance(19000);
    handlers.refresher.schedule(); // the save's own setting event, 19 s after the answer
    await settle();
    assert.equal(named('reviewLimits').length, 1, 'queued: the verification read is not displaced');
    assert.equal(named('reviewLimits')[0].args[0].signal.aborted, false);
    advance(1000); // 20 s after the answer: the wait ends; the queued read runs
    await settle();
    assert.equal(model.saving, null);
    assert.equal(model.notice, UNVERIFIED_NOTICE.save);
    assert.equal(named('reviewLimits').length, 2);
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.match(model.notice, /^Limit saved. The next review attempt/, 'and it still settles the save');
  });
  it('a stale answer delivered while the next save is verifying changes nothing', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD, { abortRejects: false });
    typeAndSubmit(tree(), '500000'); // save A
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(model.saving, null, 'A is settled');
    handlers.loadLimitSettings(); // a Reload, in flight when save B answers
    typeAndSubmit(tree(), '550000'); // save B
    named('putReviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 550000 });
    await settle();
    assert.equal(named('reviewLimits')[1].args[0].signal.aborted, true, 'B\'s answer aborts the older read');
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 300000 }); // its late answer, before B's read
    await settle();
    assert.equal(model.saving, 'save', 'B is still verifying');
    assert.equal(model.limits.maxDiffCharsText, '500000', 'the late answer is not shown');
    named('reviewLimits')[2].resolve({ ...DASHBOARD, max_diff_chars: 550000 });
    await settle();
    assert.equal(model.saving, null);
    assert.equal(model.limits.maxDiffCharsText, '550000');
  });
  it('the read after a save settles it; another admin\'s later write shows when its own read answers', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    handlers.refresher.schedule(); // another admin's setting event: queued behind the read after the save
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(model.saving, null, 'one read after the save, and the form is free');
    assert.equal(model.draft, null);
    assert.match(model.notice, /^Limit saved. The next review attempt/);
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 600000, updated_by: 'other@company.example' });
    await settle();
    assert.equal(model.notice, null, 'the save notice no longer describes the rows beside it');
    assert.match(tree().textContent, /at most\s*600,000 characters/);
    assert.match(tree().textContent, /Source\s*set on this dashboard by other@company\.example/);
  });

  it('after a failed verification, the first read that answers says what became of the save', async () => {
    const { named, model, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    named('reviewLimits')[0].reject(STORE_DOWN());
    await settle();
    assert.equal(model.notice, UNVERIFIED_NOTICE.save);
    clickReload(tree());
    clickReload(tree()); // a second reload, queued behind the first
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 600000 });
    await settle();
    // Settled by this read: no "reload before saving again" warning beside an enabled Save.
    assert.match(model.notice, /^Your limit was saved, but another value is in effect now: 600,000 characters/);
    assert.equal(model.limits.lastKnown, false);
    assert.equal(findById(tree(), 'limits-save').disabled, false, 'the kept draft can be sent again, knowingly');
  });
  it('through the real ApiClient, a config-down 503 offers the blank form and an override can be saved', async () => {
    // The server's own answers, through fetch: the 503 body must keep its source and range.
    const sent = [];
    let saved = null;
    const fetchImpl = async (url, options) => {
      sent.push({ url, options });
      const reply = (status, body) => ({ status, ok: status < 300, text: async () => JSON.stringify(body) });
      if (options.method === 'PUT') {
        saved = JSON.parse(options.body).max_diff_chars;
        return reply(200, { max_diff_chars: saved, max_diff_chars_text: String(saved), source: 'dashboard',
          updated_at: null, updated_by: 'admin@company.example' });
      }
      if (saved === null) {
        return reply(503, { error: 'config max_diff_chars unavailable: bad json', source: 'unknown', min: 50000, max: 300000 });
      }
      // The config is still unreadable; the dashboard value decides.
      return reply(200, { max_diff_chars: saved, max_diff_chars_text: String(saved), source: 'dashboard',
        config_max_diff_chars: null, config_max_diff_chars_text: null, min: 50000, max: 300000, default: 180000,
        updated_at: null, updated_by: 'admin@company.example', error: 'config max_diff_chars unavailable: bad json' });
    };
    const api = new ApiClient({ fetchImpl });
    api.csrfToken = 'token';
    const { handlers, tree: current } = harness(null, { api });
    await handlers.loadLimitSettings();
    assert.match(current().textContent, /at most\s*not known/);
    assert.match(current().textContent, /From 50,000 to 300,000\./, 'the server\'s range, not the defaults');
    assert.equal(findById(current(), 'limits-input').value, '');
    typeAndSubmit(current(), '400000'); // valid only under the default range
    await settle();
    assert.equal(sent.filter((request) => request.options.method === 'PUT').length, 0);
    typeAndSubmit(current(), '200000');
    await settle();
    const put = sent.find((request) => request.options.method === 'PUT');
    assert.equal(put.options.body, JSON.stringify({ max_diff_chars: 200000 }));
    assert.equal(put.options.headers['X-Limits-Answer'], 'write');
    await settle();
    assert.equal(sent.filter((request) => request.options.method === 'GET').length, 2, 'the read after the save');
    assert.match(current().textContent, /at most\s*200,000 characters/);
    assert.doesNotMatch(current().textContent, /last known/);
    assert.equal(findById(current(), 'limits-save').textContent, 'Saved');
  });

  it('a stale read that fails with a 401 after a save answered still reaches session handling', async () => {
    const { named, model, handlers, sessionErrors, tree } = harness(DASHBOARD, { abortRejects: false });
    handlers.loadLimitSettings(); // in flight when the save answers
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    const signedOut = new ApiError(401, { body: { error: 'session expired' } });
    named('reviewLimits')[0].reject(signedOut);
    await settle();
    assert.ok(sessionErrors.includes(signedOut), 'the 401 is handled (sign-out), stale or not');
    assert.equal(model.notice, PENDING_NOTICE.save, 'and does not touch the pending save');
    assert.equal(model.error, null);
  });

  it('a stale read that fails after a save answered is ignored; the fresh read settles the save', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD, { abortRejects: false });
    handlers.loadLimitSettings(); // in flight when the save answers
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(named('reviewLimits')[0].args[0].signal.aborted, true, 'the answer aborts the older read');
    named('reviewLimits')[0].reject(STORE_DOWN()); // its late failure arrives all the same
    await settle();
    assert.equal(model.error, null);
    assert.equal(model.notice, PENDING_NOTICE.save);
    assert.equal(model.saving, 'save', 'still waiting for the read after the save');
    assert.equal(named('reviewLimits').length, 2, 'a fresh read follows');
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(model.limits.lastKnown, false);
    assert.equal(model.saving, null);
    assert.match(model.notice, /^Limit saved. The next review attempt/);
  });

  it('a read that answers while a save is in flight cannot settle the save', async () => {
    const { named, model, handlers, tree } = harness(CONFIG);
    typeAndSubmit(tree(), '500000');
    handlers.loadLimitSettings(); // sees this tab's 500,000 written, before the PUT answers
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.equal(model.draft, '500000', 'the draft waits for the save answer');
    assert.equal(model.saving, 'save', 'a read before the answer does not free the form');
    assert.equal(findById(tree(), 'limits-save').disabled, true);
    named('putReviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    named('reviewLimits')[1].resolve({ ...DASHBOARD, max_diff_chars: 600000 }); // another tab wrote 600,000 since
    await settle();
    assert.equal(model.draft, '500000', 'not in effect: kept for another try');
    assert.match(model.notice, /another value is in effect now: 600,000 characters/);
  });

  it('a save that fails with a 503 is an error, not a save, and keeps the draft', async () => {
    const { named, model, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].reject(STORE_DOWN());
    await settle();
    assert.match(model.actionError.detail, /store could not be read/);
    assert.equal(model.notice, null);
    assert.equal(model.draft, '500000');
    assert.equal(named('reviewLimits').length, 0, 'nothing changed: no read follows');
  });

  it('a save answered with a reply it cannot read is not called saved until a read shows it', async () => {
    const { named, model, tree } = harness(DASHBOARD);
    typeAndSubmit(tree(), '500000');
    named('putReviewLimits')[0].resolve({});
    await settle();
    assert.equal(model.notice, UNCONFIRMED_PENDING_NOTICE);
    assert.equal(model.draft, '500000');
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: 500000 });
    await settle();
    assert.match(model.notice, /^Limit saved/);
    assert.equal(model.draft, null);
  });

  it('a reset that fails keeps the typed field and the value shown', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    handlers.editLimitDraft('450000');
    findById(tree(), 'limits-reset').dispatchEvent(new Event('click'));
    named('deleteReviewLimits')[0].reject(STORE_DOWN());
    await settle();
    assert.equal(model.draft, '450000');
    assert.equal(model.limits.maxDiffCharsText, '400000');
    assert.match(model.actionError.detail, /store could not be read/);
  });

  it('a confirmed reset makes the field follow the config value', async () => {
    const { named, model, handlers, tree } = harness(DASHBOARD);
    handlers.editLimitDraft('450000');
    findById(tree(), 'limits-reset').dispatchEvent(new Event('click'));
    assert.deepEqual(named('deleteReviewLimits')[0].args, [{ acknowledgement: true }], 'Use config opts in');
    // The config changed between the two requests: the read, not the acknowledgement, is shown.
    named('deleteReviewLimits')[0].resolve(DELETE_ACK);
    await settle();
    named('reviewLimits')[0].resolve({ ...CONFIG, max_diff_chars: 250000, config_max_diff_chars: 250000 });
    await settle();
    assert.equal(model.draft, null);
    assert.match(tree().textContent, /at most\s*250,000 characters/);
    assert.equal(findById(tree(), 'limits-input').value, '250000');
    assert.match(model.notice, /back on its config value/);
  });

  it('a read that does not say which value is in effect keeps the screen and asks for a reload', async () => {
    const { named, model, handlers } = harness(DASHBOARD);
    handlers.loadLimitSettings();
    named('reviewLimits')[0].resolve({ ...DASHBOARD, max_diff_chars: null });
    await settle();
    assert.equal(model.limits.maxDiffCharsText, '400000');
    assert.equal(model.limits.lastKnown, true);
    assert.equal(model.error.retryable, true);
    assert.match(model.error.recovery, /Reload/);
  });
});
