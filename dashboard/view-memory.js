/** The Memory page (#memory); memory.js holds its state and requests. */

import { cell, el, headerCell } from './dom.js';
import { formatTimestamp, relativeTime } from './format.js';

function origin(item) {
  const by = item.by === 'orchestrator' ? 'the orchestrator' : item.by || 'unknown';
  return el('span', { text: `${by}${item.pr ? `, #${item.pr}` : ''}, ${relativeTime(item.at)}`, title: formatTimestamp(item.at) });
}

function button(label, onClick, { disabled = false, primary = false } = {}) {
  return el('button', { class: primary ? 'button button--primary' : 'button button--quiet', type: 'button', disabled, text: label, on: { click: onClick } });
}

function entry(title, line, item, body, actions, extra = null) {
  return el('details', { class: 'why' }, [
    el('summary', {}, [el('span', { class: 'mono', text: title }), el('span', { text: ` ${line}` })]),
    el('div', { class: 'why__hop' }, [
      el('p', { class: 'tablenote' }, [origin(item), extra]),
      el('pre', { class: 'why__text', text: body }),
      actions.length > 0 ? el('div', { class: 'actions' }, actions) : null,
    ]),
  ]);
}

function editor(model, handlers) {
  const { draft } = model;
  const { limits } = model.data;
  const field = (id, label, node) => el('label', { class: 'field', for: id }, [el('span', { class: 'field__label', text: label }), node]);
  return el('div', { class: 'panel__section' }, [
    el('h2', { class: 'section__heading', text: draft.known ? `Edit ${draft.page}` : 'New page' }),
    draft.known ? null : field('memory-page', 'Name', el('input', {
      class: 'input', id: 'memory-page', type: 'text', value: draft.page, placeholder: 'test-layout', autocomplete: 'off', spellcheck: 'false', on: { input: (event) => handlers.type('page', event.target.value) },
    })),
    field('memory-hook', 'The line in the index: when to open this page', el('input', {
      class: 'input', id: 'memory-hook', type: 'text', value: draft.hook, maxlength: String(limits.hook), autocomplete: 'off', on: { input: (event) => handlers.type('hook', event.target.value) },
    })),
    field('memory-text', `Text, up to ${limits.text} characters`, el('textarea', {
      class: 'input', id: 'memory-text', rows: '10', value: draft.text, on: { input: (event) => handlers.type('text', event.target.value) },
    })),
    el('div', { class: 'actions' }, [
      button('Save', () => handlers.save(), { disabled: model.saving, primary: true }),
      button('Cancel', () => handlers.cancel(), { disabled: model.saving }),
    ]),
  ]);
}

export function renderMemory({ model, readOnly = true, handlers }) {
  const { data } = model;
  const busy = model.saving || model.loading;
  return el('section', { class: 'panel', 'aria-labelledby': 'memory-heading' }, [
    el('div', { class: 'panel__head' }, [
      el('h1', { class: 'panel__title', id: 'memory-heading', text: 'Memory' }),
      el('p', { class: 'panel__intent', text: 'What the orchestrator keeps about each repository. The index is part of its instructions in every review of that repository. A repository adds its own notes in .rol/orchestrator.md, .rol/memory/ and .rol/reviewers/.' }),
    ]),
    model.error ? el('div', { class: 'notice notice--strong', role: 'alert' }, [
      el('strong', { text: model.error.title }),
      model.error.detail ? el('span', { class: 'notice__detail', text: model.error.detail }) : null,
    ]) : null,
    model.notice ? el('p', { class: 'notice', role: 'status', text: model.notice }) : null,
    model.repositories.length > 0 ? el('label', { class: 'field', for: 'memory-repo' }, [
      el('span', { class: 'field__label', text: 'Repository' }),
      el('select', { class: 'control control--select', id: 'memory-repo', disabled: busy, on: { change: (event) => handlers.chooseRepository(event.target.value) } },
        model.repositories.map((item) => el('option', {
          value: item.repo, selected: item.repo === model.repo, text: `${item.repo} (${item.pages} pages, ${item.reviewers} reviewers)`,
        }))),
    ]) : null,
    model.loading ? el('p', { class: 'loading', role: 'status', text: 'Loading the memory...' }) : null,
    data && model.draft ? editor(model, handlers) : null,
    data ? el('section', { class: 'panel__section', 'aria-labelledby': 'pages-heading' }, [
      el('h2', { class: 'section__heading', id: 'pages-heading', text: `Pages (${data.pages.length} of ${data.limits.pages})` }),
      data.pages.length === 0 ? el('p', { class: 'empty', text: 'Nothing is kept yet. The orchestrator saves a page when a review taught it something a later one needs.' }) : null,
      ...data.pages.map((page) => entry(page.page, page.hook, page, page.text, readOnly ? [] : [
        button('Edit', () => handlers.edit(page), { disabled: busy }), button('Delete', () => handlers.remove(page), { disabled: busy })])),
      readOnly || model.draft ? null : button('New page', () => handlers.edit(null), { disabled: busy }),
    ]) : null,
    data ? el('section', { class: 'panel__section', 'aria-labelledby': 'reviewers-heading' }, [
      el('h2', { class: 'section__heading', id: 'reviewers-heading', text: `Reviewers it made (${data.reviewers.length} of ${data.limits.reviewers})` }),
      data.reviewers.length === 0 ? el('p', { class: 'empty', text: 'None is registered. The orchestrator makes one when no configured reviewer covers what a change needs.' }) : null,
      ...data.reviewers.map((item) => entry(item.id, item.subject, item, item.instructions, readOnly ? [] : [
        button(item.enabled ? 'Switch off' : 'Switch on', () => handlers.switchReviewer(item, !item.enabled), { disabled: busy }),
        button('Delete', () => handlers.removeReviewer(item), { disabled: busy }),
      ], el('span', { text: `${item.enabled ? 'offered in reviews' : 'switched off'}; called in ${item.uses} ${item.uses === 1 ? 'review' : 'reviews'}` }))),
    ]) : null,
    data && data.log.length > 0 ? el('section', { class: 'panel__section', 'aria-labelledby': 'log-heading' }, [
      el('h2', { class: 'section__heading', id: 'log-heading', text: 'Changes' }),
      el('div', { class: 'tablewrap' }, [el('table', { class: 'table' }, [
        el('caption', { class: 'sr-only', text: 'Changes of this memory, newest first' }),
        el('thead', {}, [el('tr', {}, ['What', 'Change', 'Why', 'By'].map((label) => headerCell(label)))]),
        el('tbody', {}, data.log.map((item) => el('tr', { class: 'row' }, [
          cell('What', [el('span', { class: 'mono', text: item.page })], { mono: true }), cell('Change', [el('span', { text: item.action })]),
          cell('Why', [el('span', { text: item.why || 'not said' })], { wide: true }), cell('By', [origin(item)])]))),
      ])]),
    ]) : null,
  ]);
}
