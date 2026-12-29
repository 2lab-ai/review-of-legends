/** The orchestrator section of the Settings page: projection, draft rules, the
 *  rendered form (dom-shim.js) and the requests app.js runs, with only HTTP faked. */

import assert from 'node:assert/strict';
import { afterEach, beforeEach, describe, it } from 'node:test';

import { ApiClient } from './api.js';
import { createDomShim, findById } from './dom-shim.js';
import { projectCatalog } from './models.js';
import {
  POLICY_MODEL, createOrchestratorHandlers, describeOrchestrator, emptyOrchestratorModel, orchestratorDraftError,
  projectOrchestrator, setOrchestratorModel,
} from './orchestrator.js';
import { renderOrchestratorSettings } from './view-settings.js';

const CONFIG = { model: '', effort: 'high', source: 'config', config: { model: '', effort: 'high' }, updated_at: null, updated_by: null };
const DASHBOARD = {
  model: 'astra', effort: 'xhigh', source: 'dashboard', config: { model: '', effort: 'high' },
  updated_at: '2026-12-29T00:00:00+00:00', updated_by: 'admin@company.example',
};
const CATALOG = projectCatalog({
  available: true,
  models: [
    { id: 'astra', name: 'newest GPT Astra', group: 'alias', usable: true, alias_of: 'gpt-6.3-astra[1m]', efforts: ['low', 'high', 'xhigh'] },
    { id: 'grok-4.7', name: 'Grok', group: 'grok', usable: true, efforts: ['low', 'high'] },
    { id: 'claude-opus-5-6', name: 'Opus', group: 'claude', usable: false, reason: 'no account' },
  ],
});

let previousDocument;
beforeEach(() => {
  previousDocument = globalThis.document;
  globalThis.document = createDomShim().document;
});
afterEach(() => { globalThis.document = previousDocument; });

function render(payload, { readOnly = false, draft = null, onSave = () => {}, onReset = () => {} } = {}) {
  const setting = projectOrchestrator(payload);
  const model = { ...emptyOrchestratorModel(), setting, draft: draft || { model: setting.model, effort: setting.effort } };
  return renderOrchestratorSettings({
    model, catalog: CATALOG, readOnly, now: Date.parse('2026-12-29T01:00:00Z'), onDraft: () => {}, onSave, onReset, onReload: () => {},
  });
}

describe('the orchestrator setting', () => {
  it('is read only from an answer that names what is in effect', () => {
    assert.deepEqual(projectOrchestrator(DASHBOARD).config, { model: '', effort: 'high' });
    for (const broken of [null, {}, { ...CONFIG, effort: 'huge' }, { ...CONFIG, source: 'elsewhere' }, { model: 'x' }]) {
      assert.equal(projectOrchestrator(broken), null);
    }
  });

  it('says which model leads, also when it is the policy\'s', () => {
    assert.equal(describeOrchestrator(projectOrchestrator(CONFIG)), `${POLICY_MODEL} · high`);
    assert.equal(describeOrchestrator(projectOrchestrator(DASHBOARD), CATALOG), 'astra (now gpt-6.3-astra[1m]) · xhigh');
    assert.equal(describeOrchestrator({ model: 'grok-4.7', effort: '' }), 'grok-4.7 · proxy default effort');
  });

  it('refuses what the server would refuse', () => {
    assert.equal(orchestratorDraftError({ model: '', effort: 'high' }, CATALOG), null);
    assert.equal(orchestratorDraftError({ model: 'astra', effort: '' }, CATALOG), null);
    assert.match(orchestratorDraftError({ model: 'claude-opus-5-6', effort: 'high' }, CATALOG), /cannot be used/);
    assert.match(orchestratorDraftError({ model: 'a b', effort: 'high' }, CATALOG), /cannot be used/);
    assert.match(orchestratorDraftError({ model: '', effort: 'huge' }, CATALOG), /not a known effort/);
  });

  it('keeps the effort across a model change only when the new model offers it', () => {
    assert.deepEqual(setOrchestratorModel({ model: 'astra', effort: 'xhigh' }, 'grok-4.7', CATALOG), { model: 'grok-4.7', effort: '' });
    assert.deepEqual(setOrchestratorModel({ model: 'astra', effort: 'high' }, 'grok-4.7', CATALOG), { model: 'grok-4.7', effort: 'high' });
    assert.deepEqual(setOrchestratorModel({ model: 'astra', effort: 'xhigh' }, '', CATALOG), { model: '', effort: 'xhigh' });
  });
});

describe('the rendered section', () => {
  it('shows an admin the form, and Use config only for a dashboard value', () => {
    const fromConfig = render(CONFIG);
    assert.ok(findById(fromConfig, 'orchestrator-model'));
    assert.ok(findById(fromConfig, 'orchestrator-effort'));
    assert.equal(findById(fromConfig, 'orchestrator-reset'), null);
    assert.equal(findById(fromConfig, 'orchestrator-save').disabled, false, 'saving a config value pins it here');
    const fromDashboard = render(DASHBOARD);
    assert.ok(findById(fromDashboard, 'orchestrator-reset'));
    assert.equal(findById(fromDashboard, 'orchestrator-save').disabled, true, 'nothing changed');
    assert.match(fromDashboard.textContent, /set on this dashboard by admin@company\.example/);
  });

  it('shows the effort that Save would send, also one the catalog does not list for the model', () => {
    const section = render({ ...DASHBOARD, model: 'grok-4.7', effort: 'xhigh' });
    const chosen = findById(section, 'orchestrator-effort').childNodes.filter((option) => option.selected);
    assert.deepEqual(chosen.map((option) => option.textContent), ['xhigh (not listed for this model)']);
  });

  it('shows a viewer what is in effect and no control', () => {
    const section = render(DASHBOARD, { readOnly: true });
    assert.match(section.textContent, /astra \(now gpt-6\.3-astra\[1m\]\) · xhigh/);
    assert.equal(findById(section, 'orchestrator-save'), null);
    assert.equal(findById(section, 'orchestrator-model'), null);
  });
});

describe('the requests', () => {
  function harness(answer) {
    const model = emptyOrchestratorModel();
    const calls = [];
    const errors = [];
    const api = Object.fromEntries(['orchestrator', 'putOrchestrator', 'deleteOrchestrator'].map((name) => [name, async (body) => {
      calls.push([name, body]);
      return answer(name, body);
    }]));
    const handlers = createOrchestratorHandlers({
      getModel: () => model, getCatalog: () => CATALOG, api, render: () => {},
      handleError: (error, show) => { errors.push(error); show({ title: error.message }); },
    });
    return { model, calls, errors, handlers };
  }

  it('loads, saves the draft and goes back to the config', async () => {
    const { model, calls, handlers } = harness((name, body) => (
      name === 'putOrchestrator' ? { ...DASHBOARD, ...body } : CONFIG));
    await handlers.loadOrchestrator();
    assert.deepEqual(model.draft, { model: '', effort: 'high' });
    handlers.editOrchestrator({ model: 'astra' });
    handlers.editOrchestrator({ effort: 'xhigh' });
    await handlers.saveOrchestrator();
    assert.deepEqual(calls.at(-1), ['putOrchestrator', { model: 'astra', effort: 'xhigh' }]);
    assert.equal(model.setting.source, 'dashboard');
    assert.match(model.notice, /next review attempt/);
    await handlers.resetOrchestrator();
    assert.equal(calls.at(-1)[0], 'deleteOrchestrator');
    assert.equal(model.setting.source, 'config');
    assert.deepEqual(model.draft, { model: '', effort: 'high' });
  });

  it('sends nothing the server would refuse, and keeps the draft when a save fails', async () => {
    let fail = false;
    const { model, calls, handlers } = harness(() => { if (fail) throw new Error('down'); return CONFIG; });
    await handlers.loadOrchestrator();
    model.draft = { model: 'claude-opus-5-6', effort: 'high' };
    await handlers.saveOrchestrator();
    assert.equal(calls.length, 1);
    model.draft = { model: 'astra', effort: 'high' };
    fail = true;
    await handlers.saveOrchestrator();
    assert.deepEqual(model.draft, { model: 'astra', effort: 'high' });
    assert.equal(model.error.title, 'down');
    assert.equal(model.saving, false);
  });

  it('keeps what is typed when another tab changed a setting, and follows it in what is not', async () => {
    let inEffect = CONFIG;
    const { model, handlers } = harness(() => inEffect);
    await handlers.loadOrchestrator();
    handlers.editOrchestrator({ effort: 'low' });
    inEffect = DASHBOARD;
    await handlers.loadOrchestrator({ keepDraft: true });
    assert.deepEqual(model.draft, { model: 'astra', effort: 'low' }, 'saving must not put the old model back');
  });

  it('keeps a choice that another tab made too, when that tab changes its mind', async () => {
    let inEffect = CONFIG;
    const { model, handlers } = harness(() => inEffect);
    await handlers.loadOrchestrator();
    handlers.editOrchestrator({ effort: 'low' });
    for (const effort of ['low', 'max']) {
      inEffect = { ...DASHBOARD, effort };
      await handlers.loadOrchestrator({ keepDraft: true });
    }
    assert.deepEqual(model.draft, { model: 'astra', effort: 'low' });
  });

  it('does not take over a value the service had to guess', async () => {
    let inEffect = { ...CONFIG, model: 'astra', config: { model: 'astra', effort: 'high' } };
    const { model, handlers } = harness(() => inEffect);
    await handlers.loadOrchestrator();
    handlers.editOrchestrator({ effort: 'low' });
    inEffect = { ...CONFIG, source: 'default', config: null, error: 'the config cannot be read' };
    await handlers.loadOrchestrator({ keepDraft: true });
    assert.deepEqual(model.draft, { model: 'astra', effort: 'low' });
  });

  it('leaves the reason of a failed save on the page when a refresh follows', async () => {
    let release;
    const answers = {
      orchestrator: async () => CONFIG,
      putOrchestrator: () => new Promise((_, reject) => { release = () => reject(new Error('down')); }),
    };
    const { model, handlers } = harness((name) => answers[name]());
    await handlers.loadOrchestrator();
    handlers.editOrchestrator({ effort: 'low' });
    const saving = handlers.saveOrchestrator();
    await handlers.loadOrchestrator({ keepDraft: true });
    release();
    await saving;
    assert.equal(model.error.title, 'down');
    assert.equal(model.draft.effort, 'low');
  });

  it('asks again when a refresh comes while an older answer is on its way', async () => {
    const answers = [CONFIG, DASHBOARD];
    let release;
    const first = new Promise((resolve) => { release = resolve; });
    const { model, calls, handlers } = harness(async () => {
      const answer = answers.shift();
      if (answer === CONFIG) await first;
      return answer;
    });
    const loading = handlers.loadOrchestrator();
    await handlers.loadOrchestrator({ keepDraft: true });
    release();
    await loading;
    assert.equal(calls.length, 2);
    assert.equal(model.setting.model, 'astra');
    assert.deepEqual(model.draft, { model: 'astra', effort: 'xhigh' });
  });

  it('writes with the CSRF guard', async () => {
    const seen = [];
    const client = new ApiClient({
      fetchImpl: async (path, options) => {
        seen.push([options.method, path]);
        return new Response(JSON.stringify(CONFIG), { status: 200, headers: { 'content-type': 'application/json' } });
      },
    });
    client.csrfToken = 'token';
    await client.putOrchestrator({ model: '', effort: 'high' });
    await client.deleteOrchestrator();
    assert.deepEqual(seen, [['PUT', '/api/settings/orchestrator'], ['DELETE', '/api/settings/orchestrator']]);
  });
});
