/** The attempt detail, actually rendered (dom-shim.js), not source-pinned. */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { createDomShim, walkElements } from './dom-shim.js';
import { refreshTicking, ticking } from './dom.js';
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
    participants: [
      { name: 'orchestrator', seconds: 1400, waited: 0, tools: 5, others: 900, model_seconds: 495, calls: 42, input_tokens: 1200, output_tokens: 30 },
      { name: 'security', seconds: 840, waited: 60, tools: 30, others: 0, model_seconds: 810, calls: 17 },
    ],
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

  it('says of everybody how long it worked and what it waited for', () => {
    const tree = render(run({ timing }));
    const table = [...walkElements(tree)].find((node) => node.id === 'time-participants' || (node.getAttribute && node.getAttribute('id') === 'time-participants'));
    assert.match(table.textContent, /Every participant \(2\)/);
    assert.match(table.textContent, /in 1,200 \/ out 30/);
    const scroller = [...walkElements(table)].find((node) => node.getAttribute && node.getAttribute('role') === 'region');
    assert.equal(scroller.getAttribute('tabindex'), '0', 'a keyboard must reach the last column');
    assert.match(table.textContent, /security14m13m 30s30s—1m17—/);
    assert.ok(!hasText(render(run({ timing: { ...timing, participants: [] } })), 'Every participant'));
  });

  it('does not call it the time an attempt took when it was cut off', () => {
    const tree = render(run({ timing: { ...timing, running: true, total: 12 } }));
    assert.ok(hasText(tree, 'ended before its time was measured'));
    assert.ok(!hasText(tree, 'took 12s'));
  });

  it('changes what it expects once the usual time is over, without a new event', () => {
    let text = 'expected to finish 19:20 to 19:32';
    const previous = globalThis.document;
    globalThis.document = createDomShim().document;
    try {
      const label = ticking(() => text);
      const root = { querySelectorAll: (selector) => (selector === '.ticking' ? [label] : []) };
      text = 'longer than usual, expected by 19:32';
      refreshTicking(root);
      assert.equal(label.textContent, text);
    } finally {
      globalThis.document = previous;
    }
    const running = render(run({ status: 'running', created_at: new Date().toISOString(), timing: { ...timing, running: true } }));
    const labels = [...walkElements(running)].filter((node) => typeof node.tick === 'function');
    assert.equal(labels.length, 1);
    assert.match(labels[0].tick(), /^expected to finish/);
  });

  it('is left out for an attempt without a time account', () => {
    assert.ok(!hasText(render(run()), 'Where the time went'));
    assert.ok(!hasText(render(run({ timing: null })), 'Where the time went'));
  });
});
