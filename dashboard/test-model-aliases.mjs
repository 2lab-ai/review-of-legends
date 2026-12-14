/** Model aliases in the picker: usable aliases first, each naming the model it
 *  picks now; then llmux's models; then the greyed Claude aliases and Claude.
 *  A run's policy names the id that ran with the alias beside it. */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { createDomShim, findAll } from './dom-shim.js';
import {
  describePolicy,
  effortOptions,
  findModel,
  groupCatalog,
  modelOptionText,
  projectCatalog,
  projectPolicyPayload,
  projectRequestPolicy,
  validatePolicyDraft,
} from './models.js';
import { modelOptions } from './view-settings.js';

const CLAUDE_REASON = 'Claude models are not available to this service: it has no Anthropic account through llmux';
const alias = (id, name, aliasOf, usable, extra = {}) => ({
  id,
  name,
  group: usable ? 'alias' : 'alias-unavailable',
  group_label: usable ? 'Newest of a family (alias)' : 'Aliases not available here',
  efforts: ['low', 'xhigh'],
  aliases: [],
  alias_of: aliasOf,
  usable,
  reason: usable ? null : CLAUDE_REASON,
  ...extra,
});

// The shape GET /api/models returns (dashboard_web.model_alias_rows + llmux rows).
const CATALOG = projectCatalog({
  available: true,
  models: [
    alias('astra', 'newest GPT Astra [1M]', 'gpt-6.3-astra[1m]', true),
    alias('sol', 'newest GPT Sol [1M]', 'gpt-6.2-sol[1m]', true),
    alias('grok', 'newest Grok', 'grok-4.7', true),
    alias('fable', 'newest Claude Fable [1M]', 'claude-fable-5-2[1m]', false),
    alias('opus', 'newest Claude Opus [1M]', 'claude-opus-5-5[1m]', false),
    alias('sonnet', 'newest Claude Sonnet [1M]', 'claude-sonnet-5-5[1m]', false),
    { id: 'claude-fable-5-2[1m]', name: 'Claude Fable 5.2', group: 'claude', group_label: 'Anthropic Claude', aliases: ['fable'], usable: false, reason: CLAUDE_REASON },
    { id: 'claude-opus-5-5[1m]', name: 'Claude Opus 5.5', group: 'claude', group_label: 'Anthropic Claude', aliases: ['opus'], usable: false, reason: CLAUDE_REASON },
    { id: 'gpt-6.3-astra[1m]', name: 'GPT-6.3-Astra [1M]', group: 'codex', group_label: 'OpenAI Codex', aliases: ['astra'], efforts: ['low', 'xhigh'], usable: true },
    { id: 'gpt-6.2-sol', name: 'GPT-6.2-Sol', group: 'codex', group_label: 'OpenAI Codex', aliases: ['sol'], efforts: ['low'], usable: true },
    { id: 'gpt-6.2-sol[1m]', name: 'GPT-6.2-Sol [1M]', group: 'codex', group_label: 'OpenAI Codex', aliases: [], efforts: ['low', 'xhigh'], usable: true },
    { id: 'grok-4.7', name: 'Grok 4.7', group: 'grok', group_label: 'xAI Grok', aliases: ['grok'], efforts: ['low', 'xhigh'], usable: true },
    { id: 'grok-4.6', name: 'Grok 4.6', group: 'grok', group_label: 'xAI Grok', aliases: [], efforts: ['low', 'xhigh'], usable: true },
  ],
});

describe('the alias rows of the catalog', () => {
  it('keeps alias_of and never lets an alias of a Claude model be usable', () => {
    assert.equal(findModel(CATALOG, 'sol').alias_of, 'gpt-6.2-sol[1m]');
    const smuggled = projectCatalog({ available: true, models: [alias('fable', 'x', 'claude-fable-5-2[1m]', true)] });
    assert.equal(smuggled.models[0].usable, false);
  });

  it('orders usable aliases, the providers, the greyed aliases, then Claude', () => {
    assert.deepEqual(groupCatalog(CATALOG.models).map((group) => group.group), ['alias', 'codex', 'grok', 'alias-unavailable', 'claude']);
    assert.deepEqual(groupCatalog(CATALOG.models)[0].models.map((model) => model.id), ['astra', 'sol', 'grok']);
  });

  it('finds the alias row, not the llmux row that lists the same name', () => {
    // llmux lists "sol" on gpt-6.2-sol (272k); the alias row picks gpt-6.2-sol[1m].
    assert.equal(findModel(CATALOG, 'sol').id, 'sol');
    assert.deepEqual(effortOptions(CATALOG, 'sol'), ['', 'low', 'xhigh']);
  });

  it('says what each option picks now, and why a greyed one cannot run', () => {
    assert.equal(modelOptionText(findModel(CATALOG, 'sol')), 'sol → gpt-6.2-sol[1m] (newest GPT Sol [1M])');
    assert.equal(modelOptionText(findModel(CATALOG, 'fable')), 'fable → claude-fable-5-2[1m] — not available (Claude)');
    assert.equal(modelOptionText(findModel(CATALOG, 'grok-4.6')), 'grok-4.6 — Grok 4.6');
    assert.equal(modelOptionText(findModel(CATALOG, 'claude-opus-5-5[1m]')), 'claude-opus-5-5[1m] — not available (Claude)');
    const lonely = projectCatalog({ available: true, models: [alias('grok', 'newest Grok', null, false, { group: 'alias-unavailable', reason: 'no model of this family is in the llmux catalog' })] });
    assert.equal(modelOptionText(lonely.models[0]), 'grok — not available (no model of this family is in the llmux catalog)');
  });

  it('renders the picker with the aliases on top and the Claude rows disabled', () => {
    const previous = globalThis.document;
    globalThis.document = createDomShim().document;
    try {
      const options = modelOptions(CATALOG, 'sol').flatMap((node) => (node.tagName === 'OPTGROUP' ? findAll(node, 'option') : [node]));
      assert.deepEqual(options.map((option) => option.value), [
        'astra', 'sol', 'grok',
        'gpt-6.3-astra[1m]', 'gpt-6.2-sol', 'gpt-6.2-sol[1m]', 'grok-4.7', 'grok-4.6',
        'fable', 'opus', 'sonnet',
        'claude-fable-5-2[1m]', 'claude-opus-5-5[1m]',
      ]);
      assert.deepEqual(options.filter((option) => option.disabled).map((option) => option.value),
        ['fable', 'opus', 'sonnet', 'claude-fable-5-2[1m]', 'claude-opus-5-5[1m]']);
      assert.deepEqual(options.filter((option) => option.selected).map((option) => option.value), ['sol']);
    } finally {
      globalThis.document = previous;
    }
  });

  it('refuses a Claude alias in a draft with the reason', () => {
    const verdict = validatePolicyDraft({ model: 'sol', effort: 'xhigh', fallback_models: ['grok', 'opus'] }, CATALOG);
    assert.equal(verdict.ok, false);
    assert.match(verdict.errors.join('\n'), /Fallback 2: Claude models are not available/);
    assert.equal(validatePolicyDraft({ model: 'sol', effort: 'xhigh', fallback_models: ['grok'] }, CATALOG).ok, true);
  });
});

describe('the model a policy names', () => {
  it('a run names the id that ran with the alias beside it', () => {
    const run = projectPolicyPayload({
      policy: {
        model: 'gpt-6.2-sol[1m]', effort: 'xhigh', fallback_models: ['grok-4.7'], source: 'config',
        aliases: { 'gpt-6.2-sol[1m]': 'sol', 'grok-4.7': 'grok', junk: 7 },
      },
    }).policy;
    assert.deepEqual(run.aliases, { 'gpt-6.2-sol[1m]': 'sol', 'grok-4.7': 'grok' });
    assert.equal(describePolicy(run), 'gpt-6.2-sol[1m] (alias sol) · xhigh → grok-4.7 (alias grok)');
  });

  it('a saved policy of aliases shows what each picks now, given the catalog', () => {
    const saved = { model: 'sol', effort: 'xhigh', fallback_models: ['grok'] };
    assert.equal(describePolicy(saved, CATALOG), 'sol (now gpt-6.2-sol[1m]) · xhigh → grok (now grok-4.7)');
    assert.equal(describePolicy(saved), 'sol · xhigh → grok');
  });

  it('a retry request body never carries the aliases a run recorded', () => {
    const pinned = projectRequestPolicy({ model: 'astra', effort: '', fallback_models: [], aliases: { 'gpt-6.3-astra[1m]': 'astra' } });
    assert.deepEqual(pinned, { model: 'astra', effort: '', fallback_models: [] });
  });
});
