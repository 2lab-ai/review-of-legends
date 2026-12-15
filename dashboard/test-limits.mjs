/** Review limits on the Settings page: projection, the typed draft, the
 *  source line, and the rendered section (dom-shim.js). */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { createDomShim, findById } from './dom-shim.js';
import { describeLimitSource, nextLimitDraft, parseLimitDraft, projectLimits, resetLimitNotice, savedLimitNotice } from './limits.js';
import { limitDraftUnchanged, renderLimitSettings, syncLimitForm } from './view-settings.js';

const CONFIG = {
  max_diff_chars: 180000, source: 'config', config_max_diff_chars: 180000,
  min: 10000, max: 2000000, default: 180000, updated_at: null, updated_by: null,
};
const DASHBOARD = {
  ...CONFIG, max_diff_chars: 400000, source: 'dashboard',
  updated_at: '2026-12-15T00:00:00+00:00', updated_by: 'admin@company.example',
};

function withShim(fn) {
  const previous = globalThis.document;
  globalThis.document = createDomShim().document;
  try {
    return fn();
  } finally {
    globalThis.document = previous;
  }
}

function render(payload, { readOnly = false, draft = null, saving = null, onSave = () => {}, onReset = () => {} } = {}) {
  const limits = projectLimits(payload);
  const model = {
    limits, draft: draft ?? String(limits.maxDiffChars), draftTouched: draft !== null, loading: false,
    saving, error: null, notice: null, loaded: true,
  };
  return renderLimitSettings({ model, readOnly, now: Date.parse('2026-12-15T01:00:00Z'), onDraft: () => {}, onSave, onReset, onReload: () => {} });
}

function texts(node) {
  return node.textContent;
}

describe('review limits projection', () => {
  it('keeps a valid answer and falls back for anything malformed', () => {
    const projected = projectLimits(DASHBOARD);
    assert.equal(projected.maxDiffChars, 400000);
    assert.equal(projected.source, 'dashboard');
    assert.equal(projected.updatedBy, 'admin@company.example');
    const broken = projectLimits({ max_diff_chars: 'lots', source: 'elsewhere', min: -1 });
    assert.equal(broken.maxDiffChars, 180000);
    assert.equal(broken.source, 'default');
    assert.equal(broken.min, 10000);
    assert.equal(projectLimits(null).maxDiffChars, 180000);
  });

  it('names where the value comes from', () => {
    const now = Date.parse('2026-12-15T01:00:00Z');
    assert.match(describeLimitSource(projectLimits(DASHBOARD), now), /^set on this dashboard by admin@company\.example, /);
    assert.equal(describeLimitSource(projectLimits(CONFIG), now), 'from config/reviewer.json (max_diff_chars)');
    assert.match(describeLimitSource(projectLimits({ ...CONFIG, source: 'default' }), now), /built-in default/);
  });
});

describe('review limits draft', () => {
  const limits = projectLimits(CONFIG);

  it('accepts a whole number in range, with digit separators', () => {
    assert.deepEqual(parseLimitDraft('400,000', limits), { ok: true, value: 400000, errors: [] });
    assert.deepEqual(parseLimitDraft(' 400_000 ', limits), { ok: true, value: 400000, errors: [] });
  });

  it('refuses what the server would refuse', () => {
    for (const draft of ['', 'lots', '4e5', '400000.5', '-5', '9999', '2000001']) {
      assert.equal(parseLimitDraft(draft, limits).ok, false, draft);
    }
    assert.deepEqual(parseLimitDraft('9999', limits).errors, ['Choose from 10,000 to 2,000,000 characters.']);
  });

  it('follows the server until the admin types', () => {
    assert.equal(nextLimitDraft('123', false, limits), '180000');
    assert.equal(nextLimitDraft('123', true, limits), '123');
  });

  it('calls a draft equal to the saved dashboard value unchanged', () => {
    const saved = projectLimits(DASHBOARD);
    assert.equal(limitDraftUnchanged({ limits: saved, draft: '400,000' }), true);
    assert.equal(limitDraftUnchanged({ limits: saved, draft: '500000' }), false);
    // A config value is never "saved" on the dashboard: saving it pins it there.
    assert.equal(limitDraftUnchanged({ limits, draft: '180000' }), false);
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
});

describe('review limits section', () => {
  it('shows the value in effect and its source to a read-only account, with no form', () => withShim(() => {
    const section = render(CONFIG, { readOnly: true });
    const shown = texts(section);
    assert.match(shown, /Review limits/);
    assert.match(shown, /180,000 characters/);
    assert.match(shown, /from config\/reviewer\.json/);
    assert.match(shown, /Read-only account/);
    assert.equal(findById(section, 'limits-input'), null);
  }));

  it('gives the admin a field, a save button and, for a dashboard value, a way back to the config', () => withShim(() => {
    const saves = [];
    const resets = [];
    const section = render(DASHBOARD, { draft: '500000', onSave: () => saves.push(1), onReset: () => resets.push(1) });
    assert.match(texts(section), /Config default/);
    assert.equal(findById(section, 'limits-input').value, '500000');
    const save = findById(section, 'limits-save');
    assert.equal(save.disabled, false);
    const reset = findById(section, 'limits-reset');
    assert.ok(reset);
    reset.dispatchEvent(new Event('click'));
    assert.equal(resets.length, 1);
  }));

  it('submits on every submit and leaves the judging to onSave (typing does not re-render)', () => withShim(() => {
    const saves = [];
    // Rendered with the saved value (Save off); the admin then types without a render.
    const section = render(DASHBOARD, { draft: '400000', onSave: () => saves.push(1) });
    const form = section.childNodes.find((node) => node.tagName === 'FORM');
    form.dispatchEvent(Object.assign(new Event('submit'), { preventDefault() {} }));
    assert.equal(saves.length, 1);
  }));

  it('relabels the button while typing: Saved only for the saved value', () => withShim(() => {
    const section = render(DASHBOARD, { draft: '400000' });
    const button = findById(section, 'limits-save');
    assert.equal(button.textContent, 'Saved');
    const limits = projectLimits(DASHBOARD);
    syncLimitForm(parseLimitDraft('500000', limits), { unchanged: false });
    assert.equal(button.textContent, 'Save limit');
    assert.equal(button.disabled, false);
    syncLimitForm(parseLimitDraft('400000', limits), { unchanged: true });
    assert.equal(button.textContent, 'Saved');
    assert.equal(button.disabled, true);
  }));

  it('disables save for a bad draft and for the value already saved', () => withShim(() => {
    assert.equal(findById(render(DASHBOARD, { draft: '5' }), 'limits-save').disabled, true);
    assert.equal(findById(render(DASHBOARD, { draft: '400000' }), 'limits-save').disabled, true);
    assert.equal(findById(render(CONFIG), 'limits-reset'), null, 'a config value has nothing to reset');
  }));
});
