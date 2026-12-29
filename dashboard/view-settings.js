/** Settings: the model policy the review service runs with, the repositories
 * it reviews, who is admin, and what PR authors set and wrote through
 * `@review-of-legends` comments (read-only for everyone). Reviewer agents
 * have their own page (view-agents.js).
 *
 * The orchestrator section sets the model and effort of the run that leads each
 * review (orchestrator.js). The review limits section shows how many characters
 * of diff one reviewer opens
 * and where that value comes from; the admin can replace it (limits.js).
 *
 * The form edits a draft; nothing changes on the server until Save. What is in
 * effect right now is always printed above the form, with its source, so an
 * operator can tell a saved dashboard policy from the config default at a glance.
 */

import {
  OWNER_NOTE,
  adminControls,
  adminFormState,
  adminRules,
  describeAdminRow,
} from './admins.js';
import {
  describeAutoApprove,
  describeAutoApproveBlocker,
  describeOutlineSource,
  describeRepositoryAgents,
  describeRepositoryProblem,
  describeRepositorySource,
  describeUiDiffBlocker,
  describeVisualOutline,
  hasOutlineOverride,
  repositoryFormState,
} from './repositories.js';
import {
  FEEDBACK_NOTE,
  FEEDBACK_RESET_NOTE,
  READ_ONLY_NOTE,
  authorsCappedNote,
  describeFeedbackSource,
  describeLanguage,
  describeWelcome,
  feedbackLink,
} from './authors.js';
import { cell, el, field, headerCell, replace, statusChip } from './dom.js';
import { formatTimestamp, relativeTime } from './format.js';
import { LIMITS_NOTE, describeLimitSource, formatChars, limitDraft, parseLimitDraft, saveBlocked } from './limits.js';
import { ORCHESTRATOR_NOTE, POLICY_MODEL, describeOrchestrator, orchestratorDraftError } from './orchestrator.js';
import {
  CLAUDE_NOTE,
  MAX_FALLBACKS,
  describePolicy,
  effortOptions,
  groupCatalog,
  modelOptionText,
  policyEquals,
  validatePolicyDraft,
} from './models.js';

export function modelOptions(catalog, selected, { allowEmpty = false, emptyLabel = 'Choose a model' } = {}) {
  const options = [];
  if (allowEmpty || !selected) options.push(el('option', { value: '', text: emptyLabel, selected: !selected }));
  const known = new Set();
  for (const group of groupCatalog(catalog ? catalog.models : [])) {
    options.push(el('optgroup', { label: group.label }, group.models.map((model) => {
      known.add(model.id);
      return el('option', {
        value: model.id,
        selected: model.id === selected,
        disabled: !model.usable,
        text: modelOptionText(model),
      });
    })));
  }
  if (selected && !known.has(selected)) {
    options.push(el('option', { value: selected, selected: true, text: `${selected} (not in the current catalog)` }));
  }
  return options;
}

export function effortSelect(id, catalog, model, value, onChange, { disabled = false } = {}) {
  const offered = effortOptions(catalog, model);
  // A saved effort the catalog does not list is still what is saved: without it the first one would look chosen.
  const levels = offered.includes(value || '') ? offered : [...offered, value];
  return el('select', { class: 'control control--select', id, disabled, on: { change: (event) => onChange(event.target.value) } },
    levels.map((level) => el('option', {
      value: level,
      selected: level === (value || ''),
      text: level === '' ? 'proxy default' : `${level}${offered.includes(level) ? '' : ' (not listed for this model)'}`,
    })));
}

function fallbackRow(index, draft, catalog, disabled, onDraft) {
  const id = `policy-fallback-${index}`;
  return el('li', { class: 'policy__row' }, [
    el('span', { class: 'policy__index mono', text: `${index + 1}` }),
    el('select', {
      class: 'control control--select policy__select',
      id,
      'aria-label': `Fallback model ${index + 1}`,
      disabled,
      on: { change: (event) => onDraft({ kind: 'fallback', index, model: event.target.value }) },
    }, modelOptions(catalog, draft.fallback_models[index], { allowEmpty: true })),
    // Position-based ids so focus survives the full re-render after a click
    // (app.js captureFocus restores by id): focus follows the slot, not the item.
    el('div', { class: 'policy__rowactions' }, [
      el('button', { class: 'button button--quiet', type: 'button', id: `${id}-up`, text: 'Up', disabled: disabled || index === 0,
        on: { click: () => onDraft({ kind: 'move', index, delta: -1 }) } }),
      el('button', { class: 'button button--quiet', type: 'button', id: `${id}-down`, text: 'Down', disabled: disabled || index === draft.fallback_models.length - 1,
        on: { click: () => onDraft({ kind: 'move', index, delta: 1 }) } }),
      el('button', { class: 'button button--quiet', type: 'button', id: `${id}-remove`, text: 'Remove', disabled,
        on: { click: () => onDraft({ kind: 'remove', index }) } }),
    ]),
  ]);
}

function inEffect(settings, now, catalog = null) {
  const { policy, source, updated_at, updated_by } = settings;
  if (!policy) return el('p', { class: 'empty', text: 'The service has not reported a model policy.' });
  const provenance = source === 'dashboard'
    ? `set on this dashboard${updated_by ? ` by ${updated_by}` : ''}${updated_at ? `, ${relativeTime(updated_at, now)}` : ''}`
    : `from config/reviewer.json (${source})`;
  return el('div', { class: 'fields' }, [
    field('In effect now', describePolicy(policy, catalog), { mono: true }),
    field('Source', provenance, { title: updated_at ? formatTimestamp(updated_at) : null }),
    settings.config_policy && source === 'dashboard'
      ? field('Config default', describePolicy(settings.config_policy, catalog), { mono: true })
      : null,
  ].filter(Boolean));
}

/** The visual outline and UI diff switches of one repository (admin), or one
 *  line saying what runs (read-only). Position-based ids, like the remove button. */
function outlineControls(row, index, { readOnly, saving, onOutline }) {
  const outline = row.visual_outline;
  const blocker = describeUiDiffBlocker(row);
  if (readOnly || !onOutline) {
    return el('div', { class: 'repo__outline' }, [
      el('span', { class: 'repo__meta quiet', text: describeVisualOutline(row) }),
      blocker ? el('span', { class: 'repo__meta quiet', text: blocker }) : null,
    ]);
  }
  const busy = saving !== null;
  const changing = saving === `outline:${row.repo}`;
  const toggle = (key, label, checked, source, disabled, title) => el('label', {
    class: 'repo__toggle', for: `repo-${key}-${index}`, title,
  }, [
    el('input', {
      type: 'checkbox',
      id: `repo-${key}-${index}`,
      checked,
      disabled: busy || disabled,
      'aria-busy': changing ? 'true' : null,
      on: { change: (event) => onOutline(row.repo, { [key === 'outline' ? 'enabled' : 'ui_diff']: event.target.checked }) },
    }),
    el('span', { text: label }),
    el('span', { class: 'quiet', text: `(${describeOutlineSource(source)})` }),
  ]);
  return el('div', { class: 'repo__outline' }, [
    el('div', { class: 'repo__toggles' }, [
      toggle('outline', 'Visual outline', outline.enabled, outline.enabled_source, false, null),
      toggle('uidiff', 'UI diff', outline.ui_diff, outline.ui_diff_source,
        !outline.ui_diff_available && !outline.ui_diff,
        outline.ui_diff_available ? 'Before/after screenshots of the changed screens, added to the outline (ui-diff)'
          : 'ui-diff is not installed on this deployment (visual_outline.ui_diff.command)'),
      hasOutlineOverride(row) ? el('button', {
        class: 'button button--quiet',
        type: 'button',
        id: `repo-outline-reset-${index}`,
        disabled: busy,
        text: 'Use config',
        'aria-label': `Use config/reviewer.json for the visual outline of ${row.repo}`,
        on: { click: () => onOutline(row.repo, { enabled: null, ui_diff: null }) },
      }) : null,
    ]),
    blocker ? el('span', { class: 'repo__meta quiet', text: blocker }) : null,
    outline.ui_diff && outline.ui_diff_available && !outline.ui_diff_config
      ? el('span', { class: 'repo__meta quiet', text: 'ui-diff needs a ui-diff.config.json in the repository, or one in visual_outline.ui_diff.configs.' })
      : null,
  ]);
}

/** The auto-approve switch of one repository (admin), or one line saying
 *  what runs (read-only). Position-based ids, like the outline switches. */
function autoApproveControls(row, index, { readOnly, saving, onAutoApprove }) {
  const approve = row.auto_approve;
  const blocker = describeAutoApproveBlocker(row);
  if (readOnly || !onAutoApprove) {
    return el('div', { class: 'repo__outline' }, [
      el('span', { class: 'repo__meta quiet', text: describeAutoApprove(row) }),
      blocker ? el('span', { class: 'repo__meta quiet', text: blocker }) : null,
    ]);
  }
  const busy = saving !== null;
  return el('div', { class: 'repo__outline' }, [
    el('div', { class: 'repo__toggles' }, [
      el('label', {
        class: 'repo__toggle',
        for: `repo-approve-${index}`,
        title: 'Approve the pull request as the approver account when every reviewer agent passes',
      }, [
        el('input', {
          type: 'checkbox',
          id: `repo-approve-${index}`,
          checked: approve.enabled,
          disabled: busy,
          'aria-busy': saving === `approve:${row.repo}` ? 'true' : null,
          on: { change: (event) => onAutoApprove(row.repo, { enabled: event.target.checked }) },
        }),
        el('span', { text: 'Auto-approve' }),
        el('span', { class: 'quiet', text: `(${describeOutlineSource(approve.source)})` }),
      ]),
      approve.source === 'dashboard' ? el('button', {
        class: 'button button--quiet',
        type: 'button',
        id: `repo-approve-reset-${index}`,
        disabled: busy,
        text: 'Use config',
        'aria-label': `Use config/reviewer.json for auto-approve of ${row.repo}`,
        on: { click: () => onAutoApprove(row.repo, { enabled: null }) },
      }) : null,
    ]),
    blocker ? el('span', { class: 'repo__meta quiet', text: blocker }) : null,
  ]);
}

function repositoryItem(row, index, { readOnly, saving, now, onRemove, onOutline, onAutoApprove }) {
  const removing = saving === row.repo;
  return el('li', { class: 'repo' }, [
    el('div', { class: 'repo__head' }, [
      el('span', { class: 'repo__name mono', text: row.repo }),
      statusChip(row.source === 'dashboard' ? 'added' : 'config', row.source === 'dashboard' ? 'active' : 'muted'),
      // Position-based id, like the fallback rows: after a removal focus lands
      // on the next row's button instead of being lost.
      !readOnly && row.source === 'dashboard'
        ? el('button', {
          class: 'button button--quiet repo__remove',
          type: 'button',
          id: `repo-remove-${index}`,
          'aria-label': `Remove ${row.repo}`,
          disabled: saving !== null,
          'aria-busy': removing ? 'true' : null,
          text: removing ? 'Removing...' : 'Remove',
          on: { click: () => onRemove(row.repo) },
        })
        : null,
    ]),
    el('span', {
      class: 'repo__meta quiet',
      text: describeRepositorySource(row, now),
      title: row.added_at ? formatTimestamp(row.added_at) : null,
    }),
    el('span', { class: 'repo__meta quiet', text: describeRepositoryAgents(row) }),
    outlineControls(row, index, { readOnly, saving, onOutline }),
    autoApproveControls(row, index, { readOnly, saving, onAutoApprove }),
    row.problem ? el('p', { class: 'notice', role: 'status', text: describeRepositoryProblem(row) }) : null,
  ]);
}

function repositoryRules(model) {
  return { rows: model.rows, allowedOwners: model.allowedOwners, maxAdded: model.maxAdded };
}

function repositoryForm(model, { onDraft, onAdd }) {
  const adding = model.saving === 'add';
  const form = repositoryFormState(model.draft, repositoryRules(model), { busy: model.saving !== null });
  const owner = model.allowedOwners.length > 0 ? model.allowedOwners[0] : 'owner';
  return el('form', { class: 'repo-add', on: { submit: (event) => { event.preventDefault(); onAdd(); } } }, [
    el('label', { class: 'control__label', for: 'repo-add-input', text: 'Add a repository' }),
    el('div', { class: 'repo-add__row' }, [
      // readonly, not disabled, while adding: a disabled input drops focus.
      el('input', {
        class: 'control repo-add__input mono',
        id: 'repo-add-input',
        type: 'text',
        value: model.draft,
        placeholder: `${owner}/<repository>`,
        autocomplete: 'off',
        autocapitalize: 'off',
        spellcheck: 'false',
        readonly: adding,
        'aria-describedby': 'repo-add-errors repo-add-note',
        on: { input: (event) => onDraft(event.target.value) },
      }),
      el('button', {
        class: 'button button--primary',
        type: 'submit',
        id: 'repo-add-button',
        disabled: !form.canAdd,
        'aria-busy': adding ? 'true' : null,
        text: adding ? 'Adding...' : 'Add repository',
      }),
    ]),
    el('ul', { class: 'policy__errors', id: 'repo-add-errors', role: 'alert', hidden: form.errors.length === 0 },
      form.errors.map((message) => el('li', { text: message }))),
    el('p', { class: 'prose prose--quiet', id: 'repo-add-note', text: model.note }),
  ]);
}

/** Patch the add button and the inline errors while typing, without rebuilding the input. */
export function syncRepositoryForm(form) {
  const button = document.getElementById('repo-add-button');
  if (button) button.disabled = !form.canAdd;
  const errors = document.getElementById('repo-add-errors');
  if (errors) {
    replace(errors, form.errors.map((message) => el('li', { text: message })));
    errors.hidden = form.errors.length === 0;
  }
}

function errorNotice(error, onReload) {
  return el('div', { class: 'notice notice--strong', role: 'alert' }, [
    el('strong', { text: error.title }),
    error.detail ? el('span', { class: 'notice__detail', text: error.detail }) : null,
    error.recovery ? el('span', { class: 'notice__detail', text: error.recovery }) : null,
    onReload ? el('button', { class: 'button', type: 'button', text: 'Reload', on: { click: onReload } }) : null,
  ]);
}

/** The model and effort of the orchestrator: what is in effect, and (admin) the form that changes it. */
export function renderOrchestratorSettings({ model, catalog, readOnly = false, now = Date.now(), onDraft, onSave, onReset, onReload }) {
  const { setting, draft, saving } = model;
  const body = [
    el('h2', { class: 'section__heading', id: 'orchestrator-heading', text: 'Orchestrator' }),
    el('p', { class: 'prose prose--quiet', text: ORCHESTRATOR_NOTE }),
  ];
  if (model.error) body.push(errorNotice(model.error, onReload));
  if (model.notice) body.push(el('div', { class: 'notice', role: 'status' }, [el('span', { text: model.notice })]));
  if (setting) {
    const set = setting.source === 'dashboard';
    body.push(el('div', { class: 'fields' }, [
      field('In effect now', describeOrchestrator(setting, catalog), { mono: true }),
      field('Source', set
        ? `set on this dashboard${setting.updated_by ? ` by ${setting.updated_by}` : ''}${setting.updated_at ? `, ${relativeTime(setting.updated_at, now)}` : ''}`
        : setting.source === 'config' ? 'from config/reviewer.json (orchestrator)' : 'the built-in default',
      { title: setting.updated_at ? formatTimestamp(setting.updated_at) : null }),
      set && setting.config ? field('Config default', describeOrchestrator(setting.config, catalog), { mono: true }) : null,
    ].filter(Boolean)));
    if (setting.error) body.push(el('p', { class: 'notice', role: 'status', text: setting.error }));
  }
  if (model.loading) body.push(el('p', { class: 'loading', role: 'status', text: 'Loading the orchestrator setting...' }));
  if (readOnly && setting) body.push(el('p', { class: 'prose prose--quiet', text: 'Read-only account: only an admin can change the orchestrator.' }));
  if (!readOnly && setting && draft) {
    const problem = orchestratorDraftError(draft, catalog);
    const unchanged = setting.source === 'dashboard' && draft.model === setting.model && draft.effort === setting.effort;
    body.push(el('form', { class: 'policy', on: { submit: (event) => { event.preventDefault(); if (!problem && !saving && !unchanged) onSave(); } } }, [
      el('div', { class: 'filters' }, [
        el('div', { class: 'filters__group filters__group--grow' }, [
          el('label', { class: 'control__label', for: 'orchestrator-model', text: 'Model' }),
          el('select', {
            class: 'control control--select',
            id: 'orchestrator-model',
            disabled: saving,
            on: { change: (event) => onDraft({ model: event.target.value }) },
          }, modelOptions(catalog, draft.model, { allowEmpty: true, emptyLabel: POLICY_MODEL })),
        ]),
        el('div', { class: 'filters__group' }, [
          el('label', { class: 'control__label', for: 'orchestrator-effort', text: 'Effort' }),
          effortSelect('orchestrator-effort', catalog, draft.model, draft.effort, (effort) => onDraft({ effort }), { disabled: saving }),
        ]),
      ]),
      problem ? el('ul', { class: 'policy__errors', role: 'alert' }, [el('li', { text: problem })]) : null,
      el('div', { class: 'policy__actions' }, [
        el('button', {
          class: 'button button--primary',
          type: 'submit',
          id: 'orchestrator-save',
          disabled: saving || !!problem || unchanged,
          'aria-busy': saving ? 'true' : null,
          text: saving ? 'Saving...' : unchanged ? 'Saved' : 'Save orchestrator',
        }),
        setting.source === 'dashboard'
          ? el('button', { class: 'button', type: 'button', id: 'orchestrator-reset', disabled: saving, text: 'Use config', on: { click: onReset } })
          : null,
      ]),
      el('p', { class: 'prose prose--quiet', text: 'The effort also sets how much the orchestrator does: a low one calls few reviewers, a high one looks a second time at files without a finding. When its model fails, the models of the policy above take over. Saving applies to the next review attempt.' }),
    ]));
  }
  return el('section', { class: 'panel__section', 'aria-labelledby': 'orchestrator-heading' }, body);
}

export function renderRepositorySettings({
  model,
  readOnly = false,
  now = Date.now(),
  onDraft,
  onAdd,
  onRemove,
  onOutline,
  onAutoApprove,
  onReload,
}) {
  const body = [
    el('h2', { class: 'section__heading', id: 'repositories-heading', text: 'Repositories' }),
    el('p', { class: 'prose prose--quiet', text: 'The service polls these repositories for pull requests. Repositories from config/reviewer.json change through git; the admin can add more here.' }),
  ];
  if (model.error) body.push(errorNotice(model.error, onReload));
  // An add or remove the server refused: its reason, verbatim.
  if (model.actionError) body.push(errorNotice(model.actionError, null));
  if (model.configError) body.push(el('p', { class: 'notice', role: 'status', text: model.configError }));
  if (model.notice) body.push(el('div', { class: 'notice', role: 'status' }, [el('span', { text: model.notice })]));
  if (model.rows.length > 0) {
    body.push(el('ul', { class: 'repos' }, model.rows.map((row, index) => repositoryItem(row, index, {
      readOnly,
      saving: model.saving,
      now,
      onRemove,
      onOutline,
      onAutoApprove,
    }))));
  } else if (model.loaded) {
    body.push(el('p', { class: 'empty', text: 'The service reported no repositories.' }));
  }
  if (model.loading) body.push(el('p', { class: 'loading', role: 'status', text: 'Loading the repositories...' }));
  if (readOnly) {
    body.push(el('p', { class: 'prose prose--quiet', text: 'Read-only account: only an admin can add or remove repositories.' }));
  } else if (model.loaded) {
    body.push(repositoryForm(model, { onDraft, onAdd }));
  }
  return el('section', { class: 'panel__section', 'aria-labelledby': 'repositories-heading' }, body);
}

/** Patch the save button and the inline error while typing, without rebuilding the input.
 *  `form` is limits.js parseLimitDraft's answer. */
export function syncLimitForm(form, { busy = false } = {}) {
  const button = document.getElementById('limits-save');
  if (button) {
    button.disabled = busy || !form.ok || form.unchanged;
    if (!busy) button.textContent = form.unchanged ? 'Saved' : 'Save limit';
  }
  const error = document.getElementById('limits-errors');
  if (error) {
    error.textContent = form.error ?? '';
    error.hidden = !form.error;
  }
  // Typing retires the last change's notice (limits-handlers.js editLimitDraft): a warning
  // such as "reload before saving again" must not stay beside a Save it no longer governs.
  const notice = document.getElementById('limits-notice');
  if (notice) notice.hidden = true;
}

/** How many characters of diff the agents read: the value in effect, its
 *  source, and (admin) a field to change it or hand it back to the config. */
export function renderLimitSettings({
  model,
  readOnly = false,
  now = Date.now(),
  onDraft,
  onSave,
  onReset,
  onReload,
}) {
  const limits = model.limits;
  const body = [
    el('h2', { class: 'section__heading', id: 'limits-heading', text: 'Review limits' }),
    el('p', { class: 'prose prose--quiet', text: LIMITS_NOTE }),
  ];
  if (model.error) body.push(errorNotice(model.error, onReload));
  // A failed save or reset: its own notice, which a read neither clears nor replaces. Its
  // Reload only reads (the write may have landed with its answer lost); it sends nothing.
  if (model.actionError) body.push(errorNotice(model.actionError, onReload));
  if (model.notice) body.push(el('div', { class: 'notice', role: 'status', id: 'limits-notice' }, [el('span', { text: model.notice })]));
  if (limits) {
    if (limits.error) body.push(el('p', { class: 'notice', role: 'status', text: limits.error }));
    const count = (digits, missing) => (digits
      ? `${formatChars(digits)}${limits.lastKnown ? ' (last known)' : ''}` : missing);
    body.push(el('div', { class: 'fields' }, [
      // Last known: a change since could not be read back (limits-handlers.js).
      field('Diff one reviewer opens, at most', count(limits.maxDiffCharsText, 'not known'), { mono: true }),
      field('Source', describeLimitSource(limits, now), { title: limits.updatedAt ? formatTimestamp(limits.updatedAt) : null }),
      limits.source === 'dashboard'
        ? field('Config default', count(limits.configMaxDiffCharsText, 'could not be read'), { mono: true })
        : null,
    ].filter(Boolean)));
  }
  if (model.loading) body.push(el('p', { class: 'loading', role: 'status', text: 'Loading the review limits...' }));
  if (readOnly && limits) body.push(el('p', { class: 'prose prose--quiet', text: 'Read-only account: only an admin can change the review limits.' }));
  if (!readOnly && limits) {
    const saving = model.saving !== null;
    const draft = limitDraft(model);
    const form = parseLimitDraft(draft, limits);
    // Typing patches the button without a render (syncLimitForm): the submit
    // handler judges the draft at submit time, in onSave, never this render's.
    body.push(el('form', { class: 'repo-add', on: { submit: (event) => { event.preventDefault(); onSave(); } } }, [
      el('label', { class: 'control__label', for: 'limits-input', text: 'Characters of diff one reviewer opens (max_diff_chars)' }),
      el('div', { class: 'repo-add__row' }, [
        // readonly, not disabled, while saving: a disabled input drops focus.
        el('input', {
          class: 'control repo-add__input mono',
          id: 'limits-input',
          type: 'text',
          inputmode: 'numeric',
          value: draft,
          autocomplete: 'off',
          spellcheck: 'false',
          readonly: saving,
          'aria-describedby': 'limits-errors limits-range',
          on: { input: (event) => onDraft(event.target.value) },
        }),
        el('button', {
          class: 'button button--primary',
          type: 'submit',
          id: 'limits-save',
          // A last-known value the field filled in, or a landed save not read back, is not resent blind.
          disabled: saving || !form.ok || form.unchanged || saveBlocked(model),
          'aria-busy': model.saving === 'save' ? 'true' : null,
          text: model.saving === 'save' ? 'Saving...' : form.unchanged ? 'Saved' : 'Save limit',
        }),
        limits.source === 'dashboard'
          ? el('button', {
            class: 'button',
            type: 'button',
            id: 'limits-reset',
            // A last-known override may be replaced already: Reload first (Save stays on).
            disabled: saving || limits.lastKnown,
            title: limits.lastKnown ? 'Reload first: this value could not be confirmed.' : null,
            'aria-busy': model.saving === 'reset' ? 'true' : null,
            text: 'Use config',
            'aria-label': 'Use config/reviewer.json for max_diff_chars',
            on: { click: onReset },
          })
          : null,
      ]),
      el('p', { class: 'policy__errors', id: 'limits-errors', role: 'alert', hidden: !form.error, text: form.error ?? '' }),
      el('p', {
        class: 'prose prose--quiet',
        id: 'limits-range',
        text: `From ${limits.min.toLocaleString('en-US')} to ${limits.max.toLocaleString('en-US')}.`,
      }),
    ]));
  }
  return el('section', { class: 'panel__section', 'aria-labelledby': 'limits-heading' }, body);
}

function adminItem(row, index, { controls, saving, now, onRemove }) {
  const removing = saving === row.email;
  return el('li', { class: 'repo' }, [
    el('div', { class: 'repo__head' }, [
      el('span', { class: 'repo__name mono', text: row.email }),
      statusChip('admin', 'active'),
      // Position-based id, like the repository rows: focus survives a removal.
      controls.showRemove
        ? el('button', {
          class: 'button button--quiet repo__remove',
          type: 'button',
          id: `admin-remove-${index}`,
          'aria-label': `Remove ${row.email}`,
          disabled: saving !== null,
          'aria-busy': removing ? 'true' : null,
          text: removing ? 'Removing...' : 'Remove',
          on: { click: () => onRemove(row.email) },
        })
        : null,
    ]),
    el('span', {
      class: 'repo__meta quiet',
      text: describeAdminRow(row, now),
      title: row.added_at ? formatTimestamp(row.added_at) : null,
    }),
  ]);
}

function adminForm(model, { onDraft, onAdd }) {
  const adding = model.saving === 'add';
  const form = adminFormState(model.draft, adminRules(model), { busy: model.saving !== null });
  return el('form', { class: 'repo-add', on: { submit: (event) => { event.preventDefault(); onAdd(); } } }, [
    el('label', { class: 'control__label', for: 'admin-add-input', text: 'Grant admin to an email address' }),
    el('div', { class: 'repo-add__row' }, [
      // readonly, not disabled, while adding: a disabled input drops focus.
      el('input', {
        class: 'control repo-add__input mono',
        id: 'admin-add-input',
        // text, not email: the browser's own email check and value rewriting
        // would disagree with the server's rule, which adminFormState mirrors.
        type: 'text',
        inputmode: 'email',
        value: model.draft,
        placeholder: 'name@example.com',
        autocomplete: 'off',
        autocapitalize: 'off',
        spellcheck: 'false',
        readonly: adding,
        'aria-describedby': 'admin-add-errors admin-add-note',
        on: { input: (event) => onDraft(event.target.value) },
      }),
      el('button', {
        class: 'button button--primary',
        type: 'submit',
        id: 'admin-add-button',
        disabled: !form.canAdd,
        'aria-busy': adding ? 'true' : null,
        text: adding ? 'Adding...' : 'Add admin',
      }),
    ]),
    el('ul', { class: 'policy__errors', id: 'admin-add-errors', role: 'alert', hidden: form.errors.length === 0 },
      form.errors.map((message) => el('li', { text: message }))),
    el('p', {
      class: 'prose prose--quiet',
      id: 'admin-add-note',
      text: 'The address must be the Google account the person signs in with, verified by Google, and '
        + 'a Gmail address or a Google Workspace account: for any other address Google does not vouch for '
        + 'who holds it now, so that sign-in is refused. They get every admin right except this list.',
    }),
  ]);
}

/** Patch the add button and the inline errors while typing, without rebuilding the input. */
export function syncAdminForm(form) {
  const button = document.getElementById('admin-add-button');
  if (button) button.disabled = !form.canAdd;
  const errors = document.getElementById('admin-add-errors');
  if (errors) {
    replace(errors, form.errors.map((message) => el('li', { text: message })));
    errors.hidden = form.errors.length === 0;
  }
}

/** Who is admin. Rendered for every role: a viewer and an added admin read it,
 *  only the owner (the server's `can_edit`) gets Remove and the add form. */
export function renderAdminSettings({
  model,
  now = Date.now(),
  onDraft,
  onAdd,
  onRemove,
  onReload,
}) {
  const controls = adminControls(model);
  const body = [
    el('h2', { class: 'section__heading', id: 'admins-heading', text: 'Admins' }),
    el('p', {
      class: 'prose prose--quiet',
      text: 'Admins retry reviews and change the model policy, the review agents and the repositories. '
        + 'The owner is always admin and is the only one who grants or revokes it. A grant applies on the '
        + "person's next request; removing one signs that person out.",
    }),
  ];
  if (model.error) body.push(errorNotice(model.error, onReload));
  // An add or remove the server refused: its reason, verbatim.
  if (model.actionError) body.push(errorNotice(model.actionError, null));
  if (model.storeError) body.push(el('p', { class: 'notice', role: 'status', text: model.storeError }));
  if (model.notice) body.push(el('div', { class: 'notice', role: 'status' }, [el('span', { text: model.notice })]));
  if (model.loaded && model.owner) {
    body.push(el('ul', { class: 'repos' }, [
      el('li', { class: 'repo' }, [
        el('div', { class: 'repo__head' }, [
          el('span', { class: 'repo__name mono', text: model.owner }),
          statusChip('owner', 'muted'),
        ]),
        el('span', { class: 'repo__meta quiet', text: OWNER_NOTE }),
      ]),
      ...model.rows.map((row, index) => adminItem(row, index, { controls, saving: model.saving, now, onRemove })),
    ]));
  }
  if (model.loading) body.push(el('p', { class: 'loading', role: 'status', text: 'Loading the admins...' }));
  if (controls.note) body.push(el('p', { class: 'prose prose--quiet', text: controls.note }));
  else if (controls.showForm) body.push(adminForm(model, { onDraft, onAdd }));
  return el('section', { class: 'panel__section', 'aria-labelledby': 'admins-heading' }, body);
}

function authorRow(row, now) {
  return el('tr', { class: 'row' }, [
    cell('Author', row.login, { mono: true }),
    cell('Review language', describeLanguage(row.lang)),
    cell('Language set', row.lang && row.lang_set_at ? relativeTime(row.lang_set_at, now) : '—'),
    cell('Welcome comment', describeWelcome(row, now)),
  ]);
}

function feedbackItem(row, now) {
  const link = feedbackLink(row);
  return el('li', { class: 'repo feedback' }, [
    el('div', { class: 'repo__head' }, [
      el('span', { class: 'repo__name mono', text: describeFeedbackSource(row) }),
      row.created_at
        ? el('span', { class: 'repo__meta quiet', text: relativeTime(row.created_at, now), title: formatTimestamp(row.created_at) })
        : null,
      link ? el('a', { class: 'link link--quiet', href: link, rel: 'noreferrer noopener', text: 'Open the comment' }) : null,
    ]),
    // Author-written: text only, line breaks kept by CSS.
    el('p', { class: 'feedback__text', text: row.text }),
  ]);
}

/** PR authors' settings and feedback. No control on this section changes anything, for any account. */
export function renderAuthorSettings({ model, now = Date.now(), onReload, onMoreFeedback }) {
  const body = [
    el('h2', { class: 'section__heading', id: 'authors-heading', text: 'PR authors' }),
    el('p', { class: 'prose prose--quiet', text: READ_ONLY_NOTE }),
  ];
  if (model.error) body.push(errorNotice(model.error, onReload));
  if (model.authors.length > 0) {
    body.push(el('div', { class: 'tablewrap' }, [
      el('table', { class: 'table' }, [
        el('caption', { class: 'sr-only', text: 'PR authors with a review language or a welcome comment' }),
        el('thead', {}, [el('tr', {}, [
          headerCell('Author', { mono: true }),
          headerCell('Review language'),
          headerCell('Language set'),
          headerCell('Welcome comment'),
        ])]),
        el('tbody', {}, model.authors.map((row) => authorRow(row, now))),
      ]),
    ]));
    if (model.authorsCapped) body.push(el('p', { class: 'prose prose--quiet', text: authorsCappedNote(model.authors.length) }));
  } else if (model.loaded) {
    body.push(el('p', { class: 'empty', text: 'No author has set a language or been welcomed yet.' }));
  }
  body.push(el('h2', { class: 'section__heading', id: 'feedback-heading', text: 'Feedback' }));
  body.push(el('p', { class: 'prose prose--quiet', text: FEEDBACK_NOTE }));
  if (model.feedbackReset) body.push(el('p', { class: 'notice', role: 'status', text: FEEDBACK_RESET_NOTE }));
  if (model.feedback.length > 0) {
    body.push(el('ul', { class: 'repos', 'aria-labelledby': 'feedback-heading' }, model.feedback.map((row) => feedbackItem(row, now))));
  } else if (model.loaded) {
    body.push(el('p', { class: 'empty', text: 'No feedback yet.' }));
  }
  if (model.hasOlder && model.loaded) {
    body.push(el('button', {
      class: 'button button--quiet',
      type: 'button',
      id: 'feedback-more',
      disabled: model.loading,
      text: 'Show older feedback',
      on: { click: onMoreFeedback },
    }));
  }
  if (model.loading) body.push(el('p', { class: 'loading', role: 'status', text: 'Loading PR authors and feedback...' }));
  return el('section', { class: 'panel__section', 'aria-labelledby': 'authors-heading' }, body);
}

export function renderSettings({
  settings,
  catalog,
  draft,
  loading,
  saving,
  error,
  notice,
  now = Date.now(),
  onDraft,
  onSave,
  onReset,
  onReload,
  readOnly = false,
  orchestrator = null,
  limits = null,
  repositories = null,
  admins = null,
  authors = null,
}) {
  const body = [];
  const catalogReady = !!(catalog && catalog.available && catalog.models.length > 0);
  const disabled = saving || !catalogReady || !draft;

  if (error) {
    body.push(el('div', { class: 'notice notice--strong', role: 'alert' }, [
      el('strong', { text: error.title }),
      error.detail ? el('span', { class: 'notice__detail', text: error.detail }) : null,
      el('span', { class: 'notice__detail', text: error.recovery }),
      el('button', { class: 'button', type: 'button', text: 'Reload', on: { click: onReload } }),
    ]));
  }
  if (notice) body.push(el('div', { class: 'notice', role: 'status' }, [el('span', { text: notice })]));

  if (settings) body.push(inEffect(settings, now, catalog));

  if (readOnly) {
    body.push(el('p', { class: 'prose prose--quiet', text: 'Read-only account: the policy in effect is shown above; only an admin can change it.' }));
    return el('section', { class: 'panel', 'aria-labelledby': 'settings-heading' }, [
      el('div', { class: 'panel__head' }, [
        el('h1', { class: 'panel__title', id: 'settings-heading', text: 'Settings' }),
        el('p', { class: 'panel__intent', text: 'Which models review pull requests, at what effort, and in which fallback order.' }),
      ]),
      ...body,
      orchestrator ? renderOrchestratorSettings({ ...orchestrator, catalog, readOnly: true, now }) : null,
      limits ? renderLimitSettings({ ...limits, readOnly: true, now }) : null,
      repositories ? renderRepositorySettings({ ...repositories, readOnly: true, now }) : null,
      admins ? renderAdminSettings({ ...admins, now }) : null,
      authors ? renderAuthorSettings({ ...authors, now }) : null,
    ]);
  }

  if (catalog && !catalog.available) {
    body.push(el('div', { class: 'notice notice--strong', role: 'status' }, [
      el('strong', { text: 'Model catalog unavailable' }),
      el('span', { class: 'notice__detail', text: catalog.error || 'llmux did not answer the catalog request.' }),
      el('span', { class: 'notice__detail', text: 'The policy cannot be edited until the catalog loads; the policy in effect is unchanged.' }),
      el('button', { class: 'button', type: 'button', text: 'Retry loading', on: { click: onReload } }),
    ]));
  }

  if (draft) {
    const validation = validatePolicyDraft(draft, catalog);
    const unchanged = !!(settings && settings.policy && settings.source === 'dashboard' && policyEquals(draft, settings.policy));
    body.push(el('form', { class: 'policy', on: { submit: (event) => { event.preventDefault(); if (validation.ok && !disabled && !unchanged) onSave(); } } }, [
      el('div', { class: 'filters' }, [
        el('div', { class: 'filters__group filters__group--grow' }, [
          el('label', { class: 'control__label', for: 'policy-model', text: 'Default model' }),
          el('select', {
            class: 'control control--select',
            id: 'policy-model',
            disabled,
            on: { change: (event) => onDraft({ kind: 'model', model: event.target.value }) },
          }, modelOptions(catalog, draft.model)),
        ]),
        el('div', { class: 'filters__group' }, [
          el('label', { class: 'control__label', for: 'policy-effort', text: 'Effort' }),
          effortSelect('policy-effort', catalog, draft.model, draft.effort, (effort) => onDraft({ kind: 'effort', effort }), { disabled }),
        ]),
      ]),
      el('h2', { class: 'section__heading', text: 'Fallback models, in order' }),
      el('p', { class: 'prose prose--quiet', text: 'When the default model has no usage left or keeps failing, the runner tries these in order. Transient errors are retried on each model first; a used-up usage window skips to the next model at once.' }),
      draft.fallback_models.length === 0
        ? el('p', { class: 'empty', text: 'No fallback: a failure on the default model fails the agent.' })
        : el('ol', { class: 'policy__list' }, draft.fallback_models.map((_model, index) => fallbackRow(index, draft, catalog, disabled, onDraft))),
      el('button', {
        class: 'button button--quiet',
        type: 'button',
        id: 'policy-add-fallback',
        text: 'Add fallback',
        disabled: disabled || draft.fallback_models.length >= MAX_FALLBACKS,
        on: { click: () => onDraft({ kind: 'add' }) },
      }),
      el('p', { class: 'prose prose--quiet policy__claude', text: CLAUDE_NOTE }),
      validation.errors.length > 0
        ? el('ul', { class: 'policy__errors', role: 'alert' }, validation.errors.map((message) => el('li', { text: message })))
        : null,
      el('div', { class: 'policy__actions' }, [
        el('button', {
          class: 'button button--primary',
          type: 'submit',
          id: 'policy-save',
          disabled: disabled || !validation.ok || unchanged,
          'aria-busy': saving ? 'true' : null,
          text: saving ? 'Saving...' : unchanged ? 'Saved' : 'Save policy',
        }),
        settings && settings.source === 'dashboard'
          ? el('button', { class: 'button', type: 'button', id: 'policy-reset', disabled: saving, text: 'Reset to config default', on: { click: onReset } })
          : null,
      ]),
      el('p', { class: 'prose prose--quiet', text: 'Saving applies to the next review attempt the service starts; attempts already running keep their policy. A retry can still pick a different model for that one run.' }),
    ]));
  }

  if (catalog && catalog.available) {
    body.push(el('p', { class: 'tablenote' }, [
      el('span', { text: `catalog read from llmux ${relativeTime(catalog.fetched_at, now)}`, title: formatTimestamp(catalog.fetched_at) }),
      el('span', { text: `${catalog.models.filter((model) => model.usable).length} usable models, ${catalog.models.filter((model) => !model.usable).length} not available` }),
    ]));
  }
  if (loading) body.push(el('p', { class: 'loading', role: 'status', text: 'Loading the model catalog and policy...' }));

  return el('section', { class: 'panel', 'aria-labelledby': 'settings-heading' }, [
    el('div', { class: 'panel__head' }, [
      el('h1', { class: 'panel__title', id: 'settings-heading', text: 'Settings' }),
      el('p', { class: 'panel__intent', text: 'Which models review pull requests, at what effort, and in which fallback order. The choice is stored by the service and applies to every repository it reviews.' }),
    ]),
    ...body,
    orchestrator ? renderOrchestratorSettings({ ...orchestrator, catalog, readOnly: false, now }) : null,
    limits ? renderLimitSettings({ ...limits, readOnly: false, now }) : null,
    repositories ? renderRepositorySettings({ ...repositories, readOnly: false, now }) : null,
    // Its own rule, not readOnly: an added admin edits the sections above, not this one.
    admins ? renderAdminSettings({ ...admins, now }) : null,
    authors ? renderAuthorSettings({ ...authors, now }) : null,
  ]);
}
