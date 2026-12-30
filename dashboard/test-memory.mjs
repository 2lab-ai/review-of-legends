/** The Memory page: projection, the draft, what each role gets, and the requests. */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { createDomShim, findAll, walkElements } from './dom-shim.js';
import { createMemoryHandlers, emptyMemoryModel, firstRepository, pageError, projectMemory, projectRepositories } from './memory.js';
import { renderMemory } from './view-memory.js';

const CHANGED = { pr: 7, updated_at: '2026-12-30T10:00:00+00:00', updated_by: 'orchestrator' };
const DATA = {
  repo: 'acme/app',
  pages: [{ page: 'locks', hook: 'Who holds the lock', text: 'cond, then <b>state</b>', ...CHANGED }],
  reviewers: [{ id: 'wire-format', subject: 'The wire format', instructions: 'Look at bytes.', enabled: true, uses: 1, ...CHANGED }],
  log: [{ page: 'locks', action: 'added', why: 'It took a search.', ...CHANGED }],
  limits: { pages: 40, hook: 160, text: 4000, reviewers: 12 },
};
const REPOSITORIES = { repositories: [{ repo: 'acme/other', pages: 0, reviewers: 0 }, { repo: 'acme/app', pages: 1, reviewers: 1 }] };

function page() {
  const calls = [];
  const model = emptyMemoryModel();
  const api = {
    memoryRepositories: () => Promise.resolve(REPOSITORIES),
    ...Object.fromEntries(['memory', 'putMemoryPage', 'deleteMemoryPage', 'switchReviewer', 'deleteReviewer'].map((name) => [
      name, (...args) => { calls.push([name, ...args]); return Promise.resolve(DATA); }])),
  };
  const handlers = createMemoryHandlers({ getModel: () => model, api, render: () => {}, handleError: (error, show) => show({ title: String(error) }) });
  const draw = (readOnly) => {
    const previous = globalThis.document;
    globalThis.document = createDomShim().document;
    try {
      return renderMemory({ model, readOnly, handlers });
    } finally {
      globalThis.document = previous;
    }
  };
  return { calls, model, handlers, draw };
}

const texts = (tree) => [...walkElements(tree)].map((node) => node.textContent);
const buttons = (tree) => findAll(tree, 'button').map((node) => node.textContent);

describe('projection', () => {
  it('takes what the server sends and nothing else', () => {
    assert.deepEqual(projectMemory(null), { repo: '', pages: [], reviewers: [], log: [], limits: { pages: 0, hook: 0, text: 0, reviewers: 0 } });
    const [item] = projectMemory({ ...DATA, pages: [{ ...DATA.pages[0], secret: 1, pr: 'x' }, null] }).pages;
    assert.deepEqual(Object.keys(item), ['page', 'hook', 'text', 'pr', 'at', 'by']);
    assert.equal(item.pr, null);
  });

  it('opens the first repository that has something', () => {
    const repositories = projectRepositories(REPOSITORIES);
    assert.equal(firstRepository(repositories, ''), 'acme/app');
    assert.equal(firstRepository(repositories, 'acme/other'), 'acme/other');
    assert.equal(firstRepository([], 'gone'), '');
  });

  it('says what is wrong with a page before the server does', () => {
    const good = { page: 'locks', hook: 'x', text: 'y' };
    assert.equal(pageError(good, DATA.limits), null);
    for (const wrong of [{ page: 'A b' }, { hook: ' ' }, { hook: 'x'.repeat(161) }, { text: '' }, { text: 'x'.repeat(4001) }]) {
      assert.ok(pageError({ ...good, ...wrong }, DATA.limits), JSON.stringify(wrong).slice(0, 40));
    }
  });
});

describe('the page', () => {
  it('shows a text as text, and changes only to an admin', async () => {
    const { handlers, draw } = page();
    await handlers.loadMemory();
    const reader = draw(true);
    assert.ok(texts(reader).includes('cond, then <b>state</b>'));
    assert.deepEqual(buttons(reader), []);
    assert.deepEqual(buttons(draw(false)), ['Edit', 'Delete', 'New page', 'Switch off', 'Delete']);
  });

  it('saves an edited page of the repository shown', async () => {
    const { calls, model, handlers } = page();
    await handlers.loadMemory();
    handlers.edit(model.data.pages[0]);
    handlers.type('text', ' cond first ');
    await handlers.save();
    assert.deepEqual(calls.at(-1), ['putMemoryPage', 'acme/app', 'locks', { hook: 'Who holds the lock', text: 'cond first' }]);
    assert.equal(model.draft, null);
  });

  it('keeps a draft the server would refuse', async () => {
    const { calls, model, handlers } = page();
    await handlers.loadMemory();
    const before = calls.length;
    handlers.edit(null);
    handlers.type('page', 'Bad Name');
    await handlers.save();
    assert.match(model.error.title, /lower-case/);
    assert.deepEqual([calls.length, model.draft.page], [before, 'Bad Name']);
  });

  it('switches a reviewer off and deletes one', async () => {
    const { calls, model, handlers } = page();
    await handlers.loadMemory();
    await handlers.switchReviewer(model.data.reviewers[0], false);
    await handlers.removeReviewer(model.data.reviewers[0]);
    assert.deepEqual(calls.slice(-2), [['switchReviewer', 'acme/app', 'wire-format', false], ['deleteReviewer', 'acme/app', 'wire-format']]);
  });
});
