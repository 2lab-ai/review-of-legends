/** The notifications page: projection, the admin's form, drafts, and what is rendered. */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { createDomShim, findAll, walkElements } from './dom-shim.js';
import { createNotificationsHandlers, describeLast, emptyNotificationsModel, personRequest, projectNotifications } from './notifications.js';
import { renderNotifications } from './view-notifications.js';

const PERSON = {
  login: 'octo', channels: null, events: ['done', 'failed'], reached_on: ['slack'], slack_known: true, emails: ['octo@example.com'], slack_id: '',
  last: { event: 'done', channel: 'slack', status: 'sent', error: '', updated_at: '2026-12-30T10:00:00+00:00', repo: 'a/b', pr: 1 },
};
const ADMIN = { enabled: true, slack_ready: true, mine: [PERSON], people: [PERSON, { ...PERSON, login: 'hub', emails: [], slack_known: false, reached_on: [], last: null }] };

function page(data) {
  const calls = [];
  const model = { ...emptyNotificationsModel(), data: projectNotifications(data), loaded: true };
  const api = Object.fromEntries(['notifications', 'putNotifications', 'deleteNotifications', 'testNotification'].map((name) => [
    name, (...args) => { calls.push([name, ...args]); return Promise.resolve(data); }]));
  const handlers = createNotificationsHandlers({ getModel: () => model, api, render: () => {}, handleError: (error, show) => show({ title: String(error) }) });
  const draw = () => {
    const previous = globalThis.document;
    globalThis.document = createDomShim().document;
    try {
      return renderNotifications({ model, email: 'octo@example.com', handlers });
    } finally {
      globalThis.document = previous;
    }
  };
  return { calls, model, handlers, draw };
}

const texts = (tree) => [...walkElements(tree)].map((node) => node.textContent);

describe('projection', () => {
  it('keeps what is known and drops the rest', () => {
    const { mine, people } = projectNotifications({ ...ADMIN, people: [...ADMIN.people, { login: 'a b' }, null] });
    assert.deepEqual([mine[0].channels, mine[0].chosen, mine[0].events], [['slack'], false, ['done', 'failed']]);
    assert.deepEqual(people.map((person) => person.login), ['octo', 'hub']);
    assert.deepEqual(projectNotifications(null), { enabled: false, slackReady: false, mine: [], people: null });
    assert.deepEqual(projectNotifications({ mine: [{ login: 'x', channels: ['pager', 'github'], events: 'all' }] }).mine[0].channels, ['github']);
  });

  it('says what became of the last message', () => {
    assert.equal(describeLast(null), 'No message yet.');
    assert.equal(describeLast({ status: 'failed', channel: 'slack', error: 'Slack: account_inactive' }), 'Last message (Slack): not delivered. Slack: account_inactive');
  });
});

describe('the admin form', () => {
  it('becomes a request, or says what is wrong', () => {
    assert.deepEqual(personRequest({ login: ' @octo ', slackId: 'U0123ABCD', emails: 'a@b.example, c@d.example' }),
      { login: 'octo', body: { slack_id: 'U0123ABCD', emails: ['a@b.example', 'c@d.example'] } });
    for (const form of [{ login: '' }, { login: 'octo', slackId: 'octo' }, { login: 'octo', emails: 'nope' }, { login: 'octo', emails: 'a@b.c '.repeat(6) }]) {
      assert.ok(personRequest(form).error, JSON.stringify(form));
    }
  });
});

describe('the page', () => {
  it('saves what was ticked, for the person it was ticked for', async () => {
    const { calls, model, handlers, draw } = page(ADMIN);
    const [octo] = model.data.mine;
    handlers.toggle(octo, 'channels', 'github', true);
    handlers.toggle(octo, 'channels', 'slack', false);
    handlers.toggle(octo, 'events', 'started', true);
    const ticked = findAll(draw(), 'input').filter((node) => node.checked).map((node) => node.id || node.getAttribute('id'));
    assert.deepEqual(ticked, ['notify-octo-github', 'notify-octo-started', 'notify-octo-done', 'notify-octo-failed']);
    await handlers.save(octo);
    assert.deepEqual(calls, [['putNotifications', 'octo', { channels: ['github'], events: ['done', 'failed', 'started'] }]]);
    assert.deepEqual(model.drafts, {});
  });

  it('shows everybody to an admin only', () => {
    assert.ok(texts(page(ADMIN).draw()).includes('Who is who'));
    assert.ok(!texts(page({ ...ADMIN, people: null }).draw()).includes('Who is who'));
  });

  it('leads somebody without a linked account to the link', () => {
    const tree = page({ enabled: true, slack_ready: true, mine: [], people: null }).draw();
    assert.ok(texts(tree).includes('No GitHub account is linked to octo@example.com yet.'));
    assert.ok(findAll(tree, 'a').some((node) => node.getAttribute('href') === '#contributor'));
  });

  it('says when Slack is not connected and does not offer a test then', () => {
    const tree = page({ ...ADMIN, slack_ready: false, mine: [{ ...PERSON, channels: ['slack'] }] }).draw();
    assert.ok(texts(tree).includes('Slack is not connected to this service yet, so nothing arrives there.'));
    assert.ok(findAll(tree, 'button').filter((node) => /test/i.test(node.textContent)).every((node) => node.disabled || node.getAttribute('disabled') !== null));
  });

  it('keeps the form when the server refuses, and says why', async () => {
    const { model, handlers } = page(ADMIN);
    handlers.editForm({ login: 'new', slackId: 'nope' });
    await handlers.savePerson();
    assert.match(model.error.title, /Slack member ID/);
    assert.equal(model.form.login, 'new');
  });
});
