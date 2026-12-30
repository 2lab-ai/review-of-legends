/** The notifications page: projection, drafts, and what is rendered and sent. */

import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import { createDomShim, findAll, walkElements } from './dom-shim.js';
import { createNotificationsHandlers, describeLast, emptyNotificationsModel, projectNotifications } from './notifications.js';
import { renderNotifications } from './view-notifications.js';

const PERSON = {
  id: 5001, login: 'octo', channels: null, events: ['done', 'failed'], reached_on: ['slack'], slack_by: 'address',
  last: { event: 'done', channel: 'slack', status: 'sent', error: '', updated_at: '2026-12-30T10:00:00+00:00', repo: 'a/b', pr: 1 },
};
const ADMIN = { enabled: true, slack_ready: true, mine: [PERSON], people: [PERSON, { ...PERSON, id: 5002, login: 'constructor', slack_by: null, reached_on: [], last: null }] };

function page(data, { refuse = null } = {}) {
  const calls = [];
  const model = { ...emptyNotificationsModel(), data: projectNotifications(data) };
  const api = Object.fromEntries(['notifications', 'putNotifications', 'testNotification'].map((name) => [
    name, (...args) => { calls.push([name, ...args]); return refuse && name !== 'notifications' ? Promise.reject(refuse) : Promise.resolve(data); }]));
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
  return { api, calls, model, handlers, draw };
}

const texts = (tree) => [...walkElements(tree)].map((node) => node.textContent);
const ticked = (tree) => findAll(tree, 'input').filter((node) => node.checked).map((node) => node.id || node.getAttribute('id'));
const button = (tree, label) => findAll(tree, 'button').find((node) => node.textContent === label);
const isDisabled = (node) => node.disabled || node.getAttribute('disabled') !== null;

describe('projection', () => {
  it('keeps what is known and drops the rest', () => {
    const { mine, people } = projectNotifications({ ...ADMIN, people: [...ADMIN.people, { id: 1, login: 'a b' }, { login: 'nobody' }, null] });
    assert.deepEqual([mine[0].channels, mine[0].chosen, mine[0].events], [['slack'], false, ['done', 'failed']]);
    assert.deepEqual(people.map((person) => person.login), ['octo', 'constructor']);
    assert.deepEqual(projectNotifications(null), { enabled: false, slackReady: false, mine: [], people: null });
    assert.deepEqual(projectNotifications({ mine: [{ id: 9, login: 'x', channels: ['pager', 'github'], events: 'all' }] }).mine[0].channels, ['github']);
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
    assert.deepEqual(ticked(draw()), ['notify-5001-github', 'notify-5001-started', 'notify-5001-done', 'notify-5001-failed']);
    await handlers.save(octo);
    assert.deepEqual(calls, [['putNotifications', 5001, { channels: ['github'], events: ['done', 'failed', 'started'] }], ['notifications']]);
    assert.equal(model.drafts.size, 0);
  });

  it('does not make a choice of a default that was only shown', async () => {
    const { calls, model, handlers } = page(ADMIN);
    const [octo] = model.data.mine;
    handlers.toggle(octo, 'events', 'started', true);
    await handlers.save(octo);
    assert.deepEqual(calls[0], ['putNotifications', 5001, { events: ['done', 'failed', 'started'] }]);
    await handlers.save(octo);
    assert.equal(calls.length, 2, 'nothing is left to save');
  });

  it('keeps what was ticked when the server refuses, and says why', async () => {
    const { calls, model, handlers, draw } = page(ADMIN, { refuse: new Error('this GitHub account is not linked') });
    const [octo] = model.data.mine;
    handlers.toggle(octo, 'channels', 'github', true);
    await handlers.save(octo);
    assert.deepEqual(calls.map(([name]) => name), ['putNotifications', 'notifications']);
    assert.equal(model.error.title, 'this GitHub account is not linked');
    assert.ok(ticked(draw()).includes('notify-5001-github'));
    assert.ok(texts(draw()).includes('this GitHub account is not linked'));
  });

  it('says that a change was made also when it cannot be read back', async () => {
    const { api, model, handlers } = page(ADMIN);
    const [octo] = model.data.mine;
    handlers.toggle(octo, 'channels', 'github', true);
    api.notifications = () => Promise.reject(new Error('the settings cannot be read'));
    await handlers.save(octo);
    assert.deepEqual([model.notice, model.error.title, model.drafts.size, model.saving], ['Saved for octo.', 'the settings cannot be read', 0, false]);
  });

  it('reads once more when it is asked while a read is on its way', async () => {
    const { api, calls, model, handlers } = page({ ...ADMIN, people: null });
    let answer;
    api.notifications = () => new Promise((resolve) => { calls.push(['notifications']); answer = resolve; });
    const first = handlers.loadNotifications();
    handlers.loadNotifications();  // the role changed meanwhile
    answer({ ...ADMIN, people: null });
    await new Promise((resolve) => { setTimeout(resolve, 0); });
    assert.equal(calls.length, 2);
    answer(ADMIN);
    await first;
    assert.deepEqual([model.data.people.length, model.loading], [2, false]);
  });

  it('acts for the account whose button or box is used', async () => {
    const { calls, draw } = page({ ...ADMIN, mine: [PERSON, { ...PERSON, id: 5002, login: 'second' }] });
    const press = async (node, type) => { node.dispatchEvent(new Event(type)); await new Promise((resolve) => { setTimeout(resolve, 0); }); };
    const nth = (label, index) => findAll(draw(), 'button').filter((node) => node.textContent === label)[index];
    const box = findAll(draw(), 'input').find((node) => (node.id || node.getAttribute('id')) === 'notify-5002-github');
    box.checked = true;
    await press(box, 'change');
    assert.ok(isDisabled(nth('Save', 0)) && !isDisabled(nth('Save', 1)));
    await press(nth('Save', 1), 'click');
    await press(nth('Send a test message to Slack', 1), 'click');
    assert.deepEqual(calls.filter(([name]) => name !== 'notifications'), [['putNotifications', 5002, { channels: ['slack', 'github'] }], ['testNotification', 5002]]);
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
