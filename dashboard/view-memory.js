/** The Memory page (#memory); memory.js holds its state and requests. */

import { cell, el, headerCell } from './dom.js';
import { formatTimestamp, relativeTime } from './format.js';

function origin(item) {
  const by = item.by === 'orchestrator' ? 'the orchestrator' : item.by || 'unknown';
  return el('span', { text: `${by}${item.pr ? `, #${item.pr}` : ''}, ${relativeTime(item.at)}`, title: formatTimestamp(item.at) });
}

/** One note. The id keeps it open while the page is drawn again (captureOpenDetails). */
function entry(model, note, changes, handlers, extra = null) {
  return el('details', { class: 'why', id: `memory-${model.id}-${note.kind}-${note.name}` }, [
    el('summary', {}, [el('span', { class: 'mono', text: note.name }), el('span', { text: ` ${note.hook}` })]),
    el('div', { class: 'why__hop' }, [
      el('p', { class: 'tablenote' }, [origin(note), extra]),
      el('pre', { class: 'why__text', text: note.text }),
      changes.length > 0 ? el('div', { class: 'actions' }, changes.map((change) => el('button', {
        class: 'button button--quiet', type: 'button', id: `memory-${model.id}-${note.kind}-${note.name}-${change.replace(' ', '-')}`, disabled: model.busy,
        text: change[0].toUpperCase() + change.slice(1), on: { click: () => handlers.change(note, change) },
      }))) : null,
    ]),
  ]);
}

function repositoryLabel(item, repositories) {
  // Two numbers under one name: the repository was made anew, or another one took over the name.
  const same = repositories.filter((other) => other.repo === item.repo).length > 1;
  const many = (number, word) => `${number} ${word}${number === 1 ? '' : 's'}`;
  return `${item.repo}${same ? ` [${item.id}]` : ''} (${many(item.pages, 'page')}, ${many(item.reviewers, 'reviewer')})`;
}

export function renderMemory({ model, readOnly = true, handlers }) {
  const { data } = model;
  return el('section', { class: 'panel', 'aria-labelledby': 'memory-heading' }, [
    el('div', { class: 'panel__head' }, [
      el('h1', { class: 'panel__title', id: 'memory-heading', text: 'Memory' }),
      el('p', { class: 'panel__intent', text: 'What the orchestrator keeps about each repository. The index of its pages is part of its instructions in every review of that repository. To tell it something yourself, add .rol/orchestrator.md, .rol/memory/ or .rol/reviewers/ to the repository.' }),
    ]),
    model.error ? el('div', { class: 'notice notice--strong', role: 'alert' }, [
      el('strong', { text: model.error.title }),
      model.error.detail ? el('span', { class: 'notice__detail', text: model.error.detail }) : null,
    ]) : null,
    model.notice ? el('p', { class: 'notice', role: 'status', text: model.notice }) : null,
    model.loaded && model.repositories.length === 0 ? el('p', { class: 'empty', text: 'Nothing is kept yet. The orchestrator saves a page when a review taught it something a later one needs, and keeps a reviewer when changes of its kind will come again.' }) : null,
    model.repositories.length > 0 ? el('label', { class: 'field', for: 'memory-repo' }, [
      el('span', { class: 'field__label', text: 'Repository' }),
      el('select', { class: 'control control--select', id: 'memory-repo', disabled: model.busy, on: { change: (event) => handlers.chooseRepository(Number(event.target.value)) } },
        model.repositories.map((item) => el('option', { value: String(item.id), selected: item.id === model.id, text: repositoryLabel(item, model.repositories) }))),
    ]) : null,
    !data && !model.error && (!model.loaded || model.id) ? el('p', { class: 'loading', role: 'status', text: 'Loading the memory...' }) : null,
    data ? el('section', { class: 'panel__section', 'aria-labelledby': 'pages-heading' }, [
      el('h2', { class: 'section__heading', id: 'pages-heading', text: `Pages (${data.pages.length} of ${data.limits.pages})` }),
      data.pages.length === 0 ? el('p', { class: 'empty', text: 'No page is kept for this repository.' }) : null,
      ...data.pages.map((page) => entry(model, page, readOnly ? [] : ['delete'], handlers)),
    ]) : null,
    data ? el('section', { class: 'panel__section', 'aria-labelledby': 'reviewers-heading' }, [
      el('h2', { class: 'section__heading', id: 'reviewers-heading', text: `Reviewers it made (${data.reviewers.length} of ${data.limits.reviewers})` }),
      data.reviewers.length === 0 ? el('p', { class: 'empty', text: 'None is registered. The orchestrator makes one when no configured reviewer covers what a change needs.' }) : null,
      ...data.reviewers.map((item) => entry(model, item, readOnly ? [] : [item.enabled ? 'switch off' : 'switch on', 'delete'], handlers,
        el('span', { text: `; ${item.enabled ? 'offered in reviews' : 'switched off'}; called in ${item.uses} later ${item.uses === 1 ? 'review' : 'reviews'}` }))),
    ]) : null,
    data && data.log.length > 0 ? el('section', { class: 'panel__section', 'aria-labelledby': 'log-heading' }, [
      el('h2', { class: 'section__heading', id: 'log-heading', text: 'Changes' }),
      el('div', { class: 'tablewrap' }, [el('table', { class: 'table' }, [
        el('caption', { class: 'sr-only', text: 'Changes of this memory, newest first' }),
        el('thead', {}, [el('tr', {}, ['What', 'Change', 'Why', 'By'].map((label) => headerCell(label)))]),
        el('tbody', {}, data.log.map((item) => el('tr', { class: 'row' }, [
          cell('What', [el('span', { text: `${item.kind} ` }), el('span', { class: 'mono', text: item.name })]), cell('Change', [el('span', { text: item.action })]),
          cell('Why', [el('span', { text: item.why || 'not said' })], { wide: true }), cell('By', [origin(item)])]))),
      ])]),
    ]) : null,
  ]);
}
