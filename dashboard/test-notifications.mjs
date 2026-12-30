/** The notifications page: projection, drafts, and what is rendered and sent. */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { createDomShim, findAll, walkElements } from './dom-shim.js';
import { createNotificationsHandlers, describeLast, emptyNotificationsModel, projectNotifications } from './notifications.js';
import { renderNotifications } from './view-notifications.js';

const PERSON = {
  login: 'octo', channels: null, events: ['done', 'failed'], reached_on: ['slack'], slack_by: 'address',
  last: { event: 'done', channel: 'slack', status: 'sent', error: '', updated_at: '2026-12-30T10:00:00+00:00', repo: 'a/b', pr: 1 },
};
const ADMIN = { enabled: true, slack_ready: true, mine: [PERSON], people: [PERSON, { ...PERSON, login: 'constructor', slack_by: null, reached_on: [], last: null }] };

function page(data, { refuse = null } = {}) {
  const calls = [];
  const model = { ...emptyNotificationsModel(), data: projectNotifications(data), loaded: true };
  const api = Object.fromEntries(['notifications', 'putNotifications', 'testNotification'].map((name) => [
    name, (...args) => { calls.push([name, ...args]); return refuse ? Promise.reject(refuse) : Promise.resolve(data); }]));
  const handlers = createNotificationsHandlers({ getModel: () => model, api, render: () => {}, handleError: (error, show) => show({ title: String(error.message) }) });
  const draw = (admin = true) => {
    const previous = globalThis.document;
    globalThis.document = createDomShim().document;
    try {
      return renderNotifications({ model, email: 'octo@example.com', admin, handlers });
    } finally {
      globalThis.document = previous;
    }
  };
  return { calls, model, handlers, draw };
}

const texts = (tree) => [...walkElements(tree)].map((node) => node.textContent);
const ticked = (tree) => findAll(tree, 'input').filter((node) => node.checked).map((node) => node.id || node.getAttribute('id'));
const button = (tree, label) => findAll(tree, 'button').find((node) => node.textContent === label);
const isDisabled = (node) => node.disabled || node.getAttribute('disabled') !== null;

describe('projection', () => {
  it('keeps what is known and drops the rest', () => {
    const { mine, people } = projectNotifications({ ...ADMIN, people: [...ADMIN.people, { login: 'a b' }, null] });
    assert.deepEqual([mine[0].channels, mine[0].chosen, mine[0].events], [['slack'], false, ['done', 'failed']]);
    assert.deepEqual(people.map((person) => person.login), ['octo', 'constructor']);
    assert.deepEqual(projectNotifications(null), { enabled: false, slackReady: false, mine: [], people: null });
    assert.deepEqual(projectNotifications({ mine: [{ login: 'x', channels: ['pager', 'github'], events: 'all' }] }).mine[0].channels, ['github']);
  });

  it('says what became of the last message, and claims no delivery nobody saw', () => {
    assert.equal(describeLast(null), 'No message yet.');
    assert.equal(describeLast({ status: 'failed', channel: 'slack', error: 'Slack: account_inactive' }), 'Last message (Slack): not delivered. Slack: account_inactive');
    assert.equal(describeLast({ status: 'unknown', channel: 'github', error: null }), 'Last message (pull request): nobody knows whether it arrived; it is not sent again');
    assert.equal(describeLast({ status: 'toString', channel: 'slack' }), 'Last message (Slack): toString');
  });
});

describe('the page', () => {
  it('saves what was ticked, for the person it was ticked for', async () => {
    const { calls, model, handlers, draw } = page(ADMIN);
    const [octo] = model.data.mine;
    assert.ok(isDisabled(button(draw(), 'Save')), 'nothing to save yet');
    handlers.toggle(octo, 'channels', 'github', true);
    handlers.toggle(octo, 'channels', 'slack', false);
    handlers.toggle(octo, 'events', 'started', true);
    assert.deepEqual(ticked(draw()), ['notify-octo-github', 'notify-octo-started', 'notify-octo-done', 'notify-octo-failed']);
    await handlers.save(octo);
    assert.deepEqual(calls, [['putNotifications', 'octo', { channels: ['github'], events: ['done', 'failed', 'started'] }]]);
    assert.equal(model.drafts.size, 0);
  });

  it('does not make a choice of a default that was only shown', async () => {
    const { calls, model, handlers } = page(ADMIN);
    const [octo] = model.data.mine;
    handlers.toggle(octo, 'events', 'started', true);
    await handlers.save(octo);
    assert.deepEqual(calls, [['putNotifications', 'octo', { events: ['done', 'failed', 'started'] }]]);
    await handlers.save(octo);
    assert.equal(calls.length, 1);
  });

  it('keeps what was ticked when the server refuses, and says why', async () => {
    const { calls, model, handlers, draw } = page(ADMIN, { refuse: new Error('this GitHub account is not linked') });
    const [octo] = model.data.mine;
    handlers.toggle(octo, 'channels', 'github', true);
    await handlers.save(octo);
    assert.equal(calls.length, 1);
    assert.equal(model.error.title, 'this GitHub account is not linked');
    assert.ok(ticked(draw()).includes('notify-octo-github'));
    assert.ok(texts(draw()).includes('this GitHub account is not linked'));
  });

  it('shows everybody to somebody who is an admin now', () => {
    const { draw } = page(ADMIN);
    assert.ok(texts(draw()).includes('Everybody'));
    assert.ok(texts(draw()).includes('constructor'));
    assert.ok(!texts(draw(false)).includes('Everybody'), 'loaded as an admin, but the role is gone');
    assert.ok(!texts(page({ ...ADMIN, people: null }).draw()).includes('Everybody'));
  });

  it('leads somebody without a linked account to the link', () => {
    const tree = page({ enabled: true, slack_ready: true, mine: [], people: null }).draw(false);
    assert.ok(texts(tree).includes('No GitHub account is linked to octo@example.com yet.'));
    assert.ok(findAll(tree, 'a').some((node) => node.getAttribute('href') === '#contributor'));
  });

  it('offers a test message only where one can arrive', () => {
    const label = 'Send a test message to Slack';
    assert.ok(!isDisabled(button(page(ADMIN).draw(), label)));
    const tree = page({ ...ADMIN, slack_ready: false, mine: [{ ...PERSON, channels: ['slack'] }] }).draw();
    assert.ok(texts(tree).includes('Slack is not connected to this service yet, so nothing arrives there.'));
    assert.ok(isDisabled(button(tree, label)));
    assert.ok(isDisabled(button(page({ ...ADMIN, enabled: false }).draw(), label)));
  });
});
