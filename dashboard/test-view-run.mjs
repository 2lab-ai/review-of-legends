/** The attempt detail, actually rendered (dom-shim.js), not source-pinned. */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { createDomShim, walkElements } from './dom-shim.js';
import { parseHash } from './router.js';
import { renderRunDetail } from './view-run.js';

const BASELINE_NOTE = 'Baseline record: this pull request was never reviewed by the service.';

function run(overrides = {}) {
  return {
    id: 'run-1',
    repo: 'owner/name',
    pr: 12,
    head_sha: 'aaaaaaaaaaaa',
    title: 'Fix the timeout',
    url: 'https://github.com/owner/name/pull/12',
    trigger: 'poll',
    retry_of: null,
    status: 'succeeded',
    stage: null,
    agents: [],
    review_url: null,
    error: null,
    created_at: '2026-09-11T06:00:00+00:00',
    updated_at: '2026-09-11T06:05:00+00:00',
    ...overrides,
  };
}

const noop = () => {};

function render(attempt) {
  const previous = globalThis.document;
  globalThis.document = createDomShim().document;
  try {
    return renderRunDetail({
      run: attempt,
      route: parseHash('#run/run-1'),
      retryState: null,
      parentRun: null,
      childRun: null,
      events: [],
      sessionStartedAt: '2026-09-11T06:00:00+00:00',
      streamPhase: 'live',
      loading: false,
      error: null,
      onBack: noop,
      onRetry: noop,
      onReload: noop,
    });
  } finally {
    globalThis.document = previous;
  }
}

function hasText(tree, text) {
  return [...walkElements(tree)].some((node) => node.textContent === text);
}

describe('the attempt detail, rendered through view-run.js', () => {
  it('marks only a baseline attempt as never reviewed by the service', () => {
    assert.equal(hasText(render(run({ trigger: 'baseline' })), BASELINE_NOTE), true);
    for (const trigger of ['poll', 'retrigger', 'legacy']) {
      assert.equal(hasText(render(run({ trigger })), BASELINE_NOTE), false, trigger);
    }
  });
});

describe('the models of an attempt', () => {
  const policy = { model: 'sol', effort: 'xhigh', fallback_models: [], source: 'config' };

  it('names the orchestrator beside the reviewers\' policy, and only when the record has it', () => {
    const led = render(run({ llm: { policy: { ...policy, orchestrator: { model: 'astra', effort: 'high' } } } }));
    assert.ok(hasText(led, 'astra · high'));
    assert.ok(!hasText(render(run({ llm: { policy } })), 'Orchestrator'));
  });
});

describe('where the time went', () => {
  const timing = {
    total: 1500,
    queued: 480,
    usual: { low: 1080, middle: 1300, high: 1800 },
    phases: [{ id: 'reading', label: 'Orchestrator reads the change', seconds: 240 }, { id: 'reviewers', label: 'Reviewers at work', seconds: 900 }],
    participants: [],
    explained: 'The change moves a lock.',
    causes: [{ who: 'security', why: 'It followed twelve callers.' }],
  };

  it('shows the total beside what is usual, the words and a bar per phase', () => {
    const tree = render(run({ timing }));
    for (const text of ['took 25m', 'usually 18m to 30m', 'waited 8m before it started', 'The change moves a lock.', 'security: It followed twelve callers.', 'Reviewers at work']) {
      assert.ok(hasText(tree, text), text);
    }
    const bars = [...walkElements(tree)].filter((node) => String(node.tagName).toLowerCase() === 'progress');
    assert.deepEqual(bars.map((bar) => [bar.value ?? bar.getAttribute('value'), bar.getAttribute('max')]), [['240', '900'], ['900', '900']]);
  });

  it('is left out for an attempt without a time account', () => {
    assert.ok(!hasText(render(run()), 'Where the time went'));
    assert.ok(!hasText(render(run({ timing: null })), 'Where the time went'));
  });
});
