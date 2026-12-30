/** The Notifications page (#notifications); notifications.js holds its state and requests. */

import { cell, el, headerCell } from './dom.js';
import { relativeTime } from './format.js';
import { CHANNELS, EVENTS, describeChannels, describeLast, draftOf } from './notifications.js';

function boxes(person, key, options, draft, { disabled, onToggle }) {
  return el('fieldset', { class: 'field' }, [
    el('legend', { class: 'field__label', text: key === 'channels' ? 'Tell me by' : 'Tell me' }),
    ...options.map((option) => el('label', { class: 'check' }, [
      el('input', {
        type: 'checkbox',
        id: `notify-${person.login}-${option.id}`,
        checked: draft[key].includes(option.id),
        disabled,
        on: { change: (event) => onToggle(person, key, option.id, event.target.checked) },
      }),
      el('span', { text: option.label }),
    ])),
  ]);
}

function mine(model, person, handlers) {
  const draft = draftOf(model, person);
  const slack = draft.channels.includes('slack');
  return el('div', { class: 'panel__section' }, [
    el('h2', { class: 'section__heading', text: person.login }),
    boxes(person, 'channels', CHANNELS, draft, { disabled: model.saving, onToggle: handlers.toggle }),
    boxes(person, 'events', EVENTS, draft, { disabled: model.saving, onToggle: handlers.toggle }),
    slack && !model.data.slackReady ? el('p', { class: 'notice', text: 'Slack is not connected to this service yet, so nothing arrives there.' }) : null,
    el('p', { class: 'prose prose--quiet', text: `${describeLast(person.last)}${person.last && person.last.at ? ` (${relativeTime(person.last.at)})` : ''}` }),
    el('div', { class: 'actions' }, [
      el('button', { class: 'button button--primary', type: 'button', disabled: model.saving, text: 'Save', on: { click: () => handlers.save(person) } }),
      el('button', { class: 'button', type: 'button', disabled: model.saving || !model.data.slackReady, text: 'Send a test message to Slack', on: { click: () => handlers.sendTest(person) } }),
    ]),
  ]);
}

function input(id, label, value, placeholder, onInput) {
  return el('label', { class: 'field', for: id }, [
    el('span', { class: 'field__label', text: label }),
    el('input', { class: 'input', id, type: 'text', value, placeholder, autocomplete: 'off', spellcheck: 'false', on: { input: (event) => onInput(event.target.value) } }),
  ]);
}

function everybody(model, handlers) {
  const { people } = model.data;
  return el('section', { class: 'panel__section', 'aria-labelledby': 'people-heading' }, [
    el('h2', { class: 'section__heading', id: 'people-heading', text: 'Who is who' }),
    el('p', { class: 'prose', text: 'A review belongs to the author of its pull request. When a bot opened it, it belongs to the assignees and to the co-authors of its commits: that is what the addresses here are for.' }),
    people.length === 0
      ? el('p', { class: 'empty', text: 'Nobody is known yet.' })
      : el('div', { class: 'tablewrap' }, [el('table', { class: 'table' }, [
        el('caption', { class: 'sr-only', text: 'People and how they are told' }),
        el('thead', {}, [el('tr', {}, ['GitHub', 'Addresses', 'Slack member ID', 'Told by', 'Last message', ''].map((label) => headerCell(label)))]),
        el('tbody', {}, people.map((person) => el('tr', { class: 'row' }, [
          cell('GitHub', [el('span', { class: 'mono', text: person.login })], { mono: true }),
          cell('Addresses', [el('span', { text: person.emails.join(', ') || 'none' })]),
          cell('Slack member ID', [el('span', { class: 'mono', text: person.slackId || (person.emails.length > 0 ? 'found by address' : 'unknown') })], { mono: true }),
          cell('Told by', [el('span', { text: describeChannels(person) })]),
          cell('Last message', [el('span', { text: describeLast(person.last) })], { wide: true }),
          cell('', [el('div', { class: 'actions' }, [
            el('button', { class: 'button button--quiet', type: 'button', disabled: model.saving, text: 'Edit', on: { click: () => handlers.pick(person) } }),
            el('button', { class: 'button button--quiet', type: 'button', disabled: model.saving || !model.data.slackReady, text: 'Test', on: { click: () => handlers.sendTest(person) } }),
            el('button', { class: 'button button--quiet', type: 'button', disabled: model.saving, text: 'Remove', on: { click: () => handlers.removePerson(person) } }),
          ])]),
        ]))),
      ])]),
    input('person-login', 'GitHub login', model.form.login, 'octocat', (login) => handlers.editForm({ login })),
    input('person-emails', 'Addresses, as in the commits and in Slack', model.form.emails, 'name@example.com', (emails) => handlers.editForm({ emails })),
    input('person-slack', 'Slack member ID (only needed when no address finds the account)', model.form.slackId, 'U0123ABCD', (slackId) => handlers.editForm({ slackId })),
    el('button', { class: 'button button--primary', type: 'button', disabled: model.saving, text: 'Save this person', on: { click: () => handlers.savePerson() } }),
  ]);
}

export function renderNotifications({ model, email = null, handlers }) {
  const { data } = model;
  return el('section', { class: 'panel', 'aria-labelledby': 'notifications-heading' }, [
    el('div', { class: 'panel__head' }, [
      el('h1', { class: 'panel__title', id: 'notifications-heading', text: 'Notifications' }),
      el('p', { class: 'panel__intent', text: 'How you hear that a review of your pull request is done. In a pull request comment, "@review-of-legends notify" does the same.' }),
    ]),
    model.error ? el('div', { class: 'notice notice--strong', role: 'alert' }, [
      el('strong', { text: model.error.title }),
      model.error.detail ? el('span', { class: 'notice__detail', text: model.error.detail }) : null,
    ]) : null,
    model.notice ? el('p', { class: 'notice', role: 'status', text: model.notice }) : null,
    model.loading ? el('p', { class: 'loading', role: 'status', text: 'Loading the notification settings...' }) : null,
    data && !data.enabled ? el('p', { class: 'notice', text: 'Notifications are switched off in the service config.' }) : null,
    ...(data ? data.mine.map((person) => mine(model, person, handlers)) : []),
    data && data.mine.length === 0 ? el('div', { class: 'panel__section' }, [
      el('p', { class: 'prose', text: `No GitHub account is linked to ${email || 'your address'} yet.` }),
      el('a', { class: 'link', href: '#contributor', text: 'Link your GitHub account' }),
    ]) : null,
    data && data.people ? everybody(model, handlers) : null,
  ]);
}
