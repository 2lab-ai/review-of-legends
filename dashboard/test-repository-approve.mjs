/** The auto-approve switch of each repository on the Settings page:
 *  projection, wording, and the rendered checkbox (dom-shim.js). */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { createDomShim, findAll, findById } from './dom-shim.js';
import {
  autoApproveNotice,
  describeAutoApprove,
  describeAutoApproveBlocker,
  projectAutoApprove,
  projectRepositorySettings,
  repositoryActionError,
} from './repositories.js';
import { renderRepositorySettings } from './view-settings.js';

const PAYLOAD = {
  repositories: [
    { repo: 'acme-corp/web', source: 'config', agents: ['a', 'b', 'c'],
      auto_approve: { enabled: true, source: 'default', key: false } },
    { repo: 'acme-corp/api', source: 'config', agents: ['a', 'b', 'c'],
      auto_approve: { enabled: false, source: 'dashboard', key: true } },
  ],
  allowed_owners: ['acme-corp'],
  max_added: 50,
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

function render({ readOnly = false, saving = null, onAutoApprove = () => {} } = {}) {
  const projected = projectRepositorySettings(PAYLOAD);
  const model = {
    rows: projected.repositories, allowedOwners: projected.allowed_owners, maxAdded: projected.max_added,
    note: projected.note, configError: null, draft: 'acme-corp/', draftTouched: false, loading: false,
    saving, error: null, actionError: null, notice: null, loaded: true,
  };
  return renderRepositorySettings({
    model, readOnly, onDraft: () => {}, onAdd: () => {}, onRemove: () => {}, onOutline: () => {},
    onAutoApprove, onReload: () => {},
  });
}

describe('repository auto-approve projection', () => {
  it('keeps the switch and falls back for anything malformed', () => {
    const projected = projectRepositorySettings(PAYLOAD);
    assert.deepEqual(projected.repositories[0].auto_approve, PAYLOAD.repositories[0].auto_approve);
    assert.deepEqual(projectAutoApprove({ enabled: 'yes', source: 'elsewhere', key: 'x' }), {
      enabled: false, source: 'default', key: null,
    });
    assert.deepEqual(projectAutoApprove(null), { enabled: false, source: 'default', key: null });
  });

  it('says what runs and why an enabled switch approves nothing', () => {
    const [web, api] = projectRepositorySettings(PAYLOAD).repositories;
    assert.equal(describeAutoApprove(web), 'Auto-approve: on (config default)');
    assert.equal(describeAutoApprove(api), 'Auto-approve: off (set here)');
    assert.match(describeAutoApproveBlocker(web), /no approver key/);
    assert.equal(describeAutoApproveBlocker(api), null);
    const unreadable = { auto_approve: projectAutoApprove({ enabled: false, source: 'unreadable', key: true }) };
    assert.equal(describeAutoApprove(unreadable), 'Auto-approve: off (saved choice unreadable)');
    assert.match(describeAutoApproveBlocker(unreadable), /suspended/);
    assert.match(autoApproveNotice('acme-corp/api', api), /Saved for acme-corp\/api: Auto-approve: off/);
    assert.equal(repositoryActionError({ status: 400, title: 'x', detail: 'd' }, 'approve').title,
      'The auto-approve setting was not changed');
  });
});

describe('repository auto-approve switch', () => {
  it('renders a checkbox per repository that sends the choice', () => withShim(() => {
    const sent = [];
    const section = render({ onAutoApprove: (repo, flags) => sent.push([repo, flags]) });
    const web = findById(section, 'repo-approve-0');
    const api = findById(section, 'repo-approve-1');
    assert.equal(web.checked, true);
    assert.ok(!api.checked);
    api.checked = true;
    api.dispatchEvent(new Event('change'));
    assert.deepEqual(sent, [['acme-corp/api', { enabled: true }]]);
    // Only the dashboard-set row offers the way back to the config.
    assert.equal(findById(section, 'repo-approve-reset-0'), null);
    findById(section, 'repo-approve-reset-1').dispatchEvent(new Event('click'));
    assert.deepEqual(sent[1], ['acme-corp/api', { enabled: null }]);
  }));

  it('is disabled while anything saves and is a plain line for read-only accounts', () => withShim(() => {
    assert.equal(findById(render({ saving: 'approve:acme-corp/web' }), 'repo-approve-0').disabled, true);
    const readOnly = render({ readOnly: true });
    assert.equal(findById(readOnly, 'repo-approve-0'), null);
    const lines = findAll(readOnly, 'span').filter((node) => node.textContent === 'Auto-approve: on (config default)');
    assert.equal(lines.length, 1);
    assert.equal(findAll(readOnly, 'span').filter((node) => /no approver key/.test(node.textContent)).length, 1);
  }));
});
