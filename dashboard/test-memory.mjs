/** The Memory page: projection, what each role gets, whose notes are shown, and the requests. */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { createDomShim, findAll, walkElements } from './dom-shim.js';
import { createMemoryHandlers, emptyMemoryModel, projectMemory, projectRepositories } from './memory.js';
import { renderMemory } from './view-memory.js';

const CHANGED = { pr: 7, updated_at: '2026-12-30T10:00:00+00:00', updated_by: 'orchestrator' };
const PAGE = { kind: 'page', name: 'locks', hook: 'Who holds the lock', text: 'cond, then <b>state</b>', revision: 3, enabled: true, uses: 0, ...CHANGED };
const REVIEWER = { kind: 'reviewer', name: 'wire-format', hook: 'The wire format', text: 'Look at bytes.', revision: 4, enabled: true, uses: 1, ...CHANGED };
const memoryOf = (id, notes) => ({ repo_id: id, notes, log: [{ kind: 'page', name: 'locks', action: 'added', why: 'It took a search.', ...CHANGED }], limits: { pages: 40, reviewers: 12 } });

function page() {
  const calls = [];
  const kept = { 1: [PAGE, REVIEWER], 2: [{ ...PAGE, name: 'other' }] };
  const model = emptyMemoryModel();
  const api = {
    memoryRepositories: () => Promise.resolve({ repositories: Object.keys(kept).map((id) => ({ repo_id: Number(id), repo: `acme/app${id}`, pages: 1, reviewers: 1 })) }),
    memory: (id) => { calls.push(['memory', id]); return Promise.resolve(memoryOf(id, kept[id])); },
    changeMemory: (id, note, change) => {
      calls.push(['change', id, note.kind, note.name, note.revision, change]);
      const same = (item) => item.kind === note.kind && item.name === note.name;
      kept[id] = change === 'delete' ? kept[id].filter((item) => !same(item))
        : kept[id].map((item) => (same(item) ? { ...item, enabled: change === 'switch on', revision: item.revision + 10 } : item));
      return Promise.resolve(memoryOf(id, kept[id]));
    },
  };
  const handlers = createMemoryHandlers({ getModel: () => model, api, render: () => {}, handleError: (error, show) => show({ title: String(error.message) }) });
  const draw = (readOnly) => {
    const previous = globalThis.document;
    globalThis.document = createDomShim().document;
    try {
      return renderMemory({ model, readOnly, handlers });
    } finally {
      globalThis.document = previous;
    }
  };
  return { api, calls, kept, model, handlers, draw };
}

const texts = (tree) => [...walkElements(tree)].map((node) => node.textContent);
const buttons = (tree) => findAll(tree, 'button').map((node) => node.textContent);
const names = (model) => model.data && [...model.data.pages, ...model.data.reviewers].map((item) => item.name);

describe('projection', () => {
  it('takes what the server sends and nothing else', () => {
    assert.deepEqual(projectMemory(null), { id: 0, pages: [], reviewers: [], log: [], limits: { pages: 0, reviewers: 0 } });
    const [item] = projectMemory(memoryOf(1, [{ ...PAGE, secret: 1, pr: 'x' }, null])).pages;
    assert.deepEqual(Object.keys(item), ['kind', 'name', 'pr', 'at', 'by', 'hook', 'text', 'revision', 'enabled', 'uses']);
    assert.equal(item.pr, null);
    assert.deepEqual(projectRepositories({ repositories: [{ repo: 'acme/app' }, { repo_id: 5, repo: 'acme/app' }] }), [{ id: 5, repo: 'acme/app', pages: 0, reviewers: 0 }]);
  });
});

describe('the page', () => {
  it('shows a text as text, and changes only to an admin', async () => {
    const { handlers, draw } = page();
    await handlers.loadMemory();
    const reader = draw(true);
    assert.ok(texts(reader).includes('cond, then <b>state</b>'));
    assert.deepEqual(buttons(reader), []);
    assert.deepEqual(buttons(draw(false)), ['Delete', 'Switch off', 'Delete']);
  });

  it('gives each entry a lasting id, so it stays open when the page is drawn again', async () => {
    const { handlers, draw } = page();
    await handlers.loadMemory();
    const ids = (tree) => findAll(tree, 'details').map((node) => node.attributes.id || node.id);
    assert.deepEqual(ids(draw(true)), ['memory-1-page-locks', 'memory-1-reviewer-wire-format']);
    await handlers.chooseRepository(2);
    assert.deepEqual(ids(draw(true)), ['memory-2-page-other']);
  });

  it('tells two repositories of one name apart', async () => {
    const { api, handlers, draw } = page();
    api.memoryRepositories = () => Promise.resolve({ repositories: [{ repo_id: 1, repo: 'acme/app', pages: 1, reviewers: 0 }, { repo_id: 2, repo: 'acme/app', pages: 2, reviewers: 1 }] });
    await handlers.loadMemory();
    assert.deepEqual(findAll(draw(true), 'option').map((node) => node.textContent), ['acme/app [1] (1 page, 0 reviewers)', 'acme/app [2] (2 pages, 1 reviewer)']);
  });

  it('says when nothing is kept', async () => {
    const { api, handlers, draw, model } = page();
    api.memoryRepositories = () => Promise.resolve({ repositories: [] });
    await handlers.loadMemory();
    assert.equal(model.data, null);
    assert.ok(texts(draw(true)).some((line) => line.startsWith('Nothing is kept yet.')));
    assert.ok(!texts(draw(true)).includes('Loading the memory...'));
  });
});

describe('whose notes are shown', () => {
  it('never those of the repository before', async () => {
    const { api, handlers, model } = page();
    await handlers.loadMemory();
    api.memory = () => Promise.reject(new Error('down'));
    await handlers.chooseRepository(2);
    assert.deepEqual([model.id, model.data, model.error.title], [2, null, 'down']);
  });

  it('not a late answer for the one that was left', async () => {
    const { api, handlers, model } = page();
    await handlers.loadMemory();
    const read = api.memory;
    let answer;
    api.memory = (id) => (id === 2 ? new Promise((resolve) => { answer = resolve; }) : read(id));
    const slow = handlers.chooseRepository(2);
    await handlers.chooseRepository(1);
    answer(memoryOf(2, [{ ...PAGE, name: 'other' }]));
    await slow;
    assert.deepEqual([model.id, names(model)], [1, ['locks', 'wire-format']]);
  });

  it('not an older answer for the same one, nor its error', async () => {
    const { api, handlers, model } = page();
    await handlers.loadMemory();
    const waiting = [];
    api.memory = () => new Promise((resolve, reject) => { waiting.push({ resolve, reject }); });
    const settled = () => new Promise((resolve) => { setTimeout(resolve, 0); });
    const first = handlers.loadMemory();
    await settled();
    const second = handlers.loadMemory();
    await settled();
    waiting[1].resolve(memoryOf(1, [{ ...PAGE, revision: 5 }]));
    await second;
    waiting[0].resolve(memoryOf(1, [{ ...PAGE, revision: 4 }]));
    await first;
    assert.equal(model.data.pages[0].revision, 5);
    const failing = handlers.loadMemory();
    await settled();
    const last = handlers.loadMemory();
    await settled();
    waiting[3].resolve(memoryOf(1, [{ ...PAGE, revision: 6 }]));
    await last;
    waiting[2].reject(new Error('down'));
    await failing;
    assert.deepEqual([model.data.pages[0].revision, model.error], [6, null]);
  });

  it('another one when the shown one has nothing left', async () => {
    const { handlers, model, kept } = page();
    await handlers.loadMemory();
    delete kept[1];
    await handlers.loadMemory();
    assert.deepEqual([model.id, names(model)], [2, ['other']]);
  });
});

describe('a change', () => {
  it('names the version that was shown', async () => {
    const { calls, model, handlers } = page();
    await handlers.loadMemory();
    await handlers.change(model.data.reviewers[0], 'switch off');
    assert.deepEqual(calls.find(([name]) => name === 'change'), ['change', 1, 'reviewer', 'wire-format', 4, 'switch off']);
    assert.match(model.notice, /switched off/);
    assert.equal(model.busy, false);
  });

  it('switches a reviewer on again with the version it has now', async () => {
    const { calls, model, handlers, draw } = page();
    await handlers.loadMemory();
    await handlers.change(model.data.reviewers[0], 'switch off');
    assert.deepEqual(buttons(draw(false)), ['Delete', 'Switch on', 'Delete']);
    await handlers.change(model.data.reviewers[0], 'switch on');
    assert.deepEqual(calls.filter(([name]) => name === 'change')[1], ['change', 1, 'reviewer', 'wire-format', 14, 'switch on']);
    assert.deepEqual(model.data.reviewers.map((item) => [item.enabled, item.revision]), [[true, 24]]);
  });

  it('that is refused says so also when the page was read again meanwhile', async () => {
    const { api, model, handlers } = page();
    await handlers.loadMemory();
    let refuse;
    api.changeMemory = () => new Promise((resolve, reject) => { refuse = reject; });
    const changing = handlers.change(model.data.pages[0], 'delete');
    await handlers.loadMemory();
    refuse(new Error('it was changed meanwhile'));
    await changing;
    assert.equal(model.error.title, 'it was changed meanwhile');
  });

  it('that is refused shows why and what is there now', async () => {
    const { api, kept, model, handlers } = page();
    await handlers.loadMemory();
    const [note] = model.data.pages;
    kept[1] = [{ ...PAGE, text: 'Corrected.', revision: 9 }];
    api.changeMemory = () => Promise.reject(new Error('it was changed meanwhile'));
    await handlers.change(note, 'delete');
    assert.deepEqual([model.error.title, model.notice, model.data.pages[0].text], ['it was changed meanwhile', null, 'Corrected.']);
  });
});
