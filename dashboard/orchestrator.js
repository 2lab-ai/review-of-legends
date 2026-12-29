/** The orchestrator on the Settings page: the model and effort of the run that
 *  leads each review (it picks the reviewers, checks what they say and writes the
 *  report). Projection, the draft and its request body, plus the requests app.js
 *  runs; the section itself is rendered by view-settings.js. */

import { EFFORTS, MODEL_ID, effortOptions, findModel, isClaudeId } from './models.js';

export const ORCHESTRATOR_NOTE = 'One model leads each review: it reads the change, decides which reviewer agents to call, checks every finding in the code and writes the report that is posted. The reviewers themselves run on the model policy above.';
export const POLICY_MODEL = "the model policy's default model";
const SOURCES = ['dashboard', 'config', 'default'];

function text(value, max) {
  return typeof value === 'string' && value.trim() !== '' ? value.trim().slice(0, max) : null;
}

function choice(value) {
  const source = value && typeof value === 'object' ? value : null;
  if (!source || typeof source.effort !== 'string' || !EFFORTS.includes(source.effort)) return null;
  return { model: text(source.model, 80) || '', effort: source.effort };
}

/** GET/PUT/DELETE /api/settings/orchestrator, every field checked; null when it names no setting in effect. */
export function projectOrchestrator(payload) {
  const raw = payload && typeof payload === 'object' ? payload : {};
  const inEffect = choice(raw);
  if (!inEffect || !SOURCES.includes(raw.source)) return null;
  return {
    ...inEffect,
    source: raw.source,
    config: choice(raw.config),
    updated_at: text(raw.updated_at, 64),
    updated_by: text(raw.updated_by, 254),
    error: text(raw.error, 300),
  };
}

export function describeOrchestrator(value, catalog = null) {
  if (!value) return 'unknown';
  const row = value.model ? findModel(catalog, value.model) : null;
  const model = value.model
    ? `${value.model}${row && row.id === value.model && row.alias_of ? ` (now ${row.alias_of})` : ''}`
    : POLICY_MODEL;
  return `${model} · ${value.effort || 'proxy default effort'}`;
}

/** A new model keeps the effort only when it offers it. */
export function setOrchestratorModel(draft, model, catalog = null) {
  const effort = model && !effortOptions(catalog, model).includes(draft.effort) ? '' : draft.effort;
  return { model, effort };
}

/** Why the server would refuse the draft, or null. */
export function orchestratorDraftError(draft, catalog = null) {
  if (!draft) return 'Nothing to save.';
  if (!EFFORTS.includes(draft.effort)) return `"${draft.effort}" is not a known effort.`;
  if (draft.model === '') return null;
  if (!MODEL_ID.test(draft.model) || isClaudeId(draft.model)) return `"${draft.model}" cannot be used here.`;
  const row = findModel(catalog, draft.model);
  return row && !row.usable ? `${draft.model}: ${row.reason || 'not usable'}` : null;
}

export function emptyOrchestratorModel() {
  return { setting: null, draft: null, loading: false, saving: false, loaded: false, stale: false, edited: [], error: null, notice: null };
}

/** The handlers of the section; `getModel` gives the current model (a sign-out replaces it). */
export function createOrchestratorHandlers({ getModel, getCatalog, api, render, handleError }) {
  /** `quiet`: a refresh nobody asked for; what the last save said stays on the page. */
  async function run(flag, request, apply, { quiet = false } = {}) {
    const model = getModel();
    if (model.loading || model.saving) {
      // The answer on its way may be older than the change this refresh is about: ask once more after it.
      if (flag === 'loading') model.stale = true;
      return;
    }
    model[flag] = true;
    if (!quiet) {
      model.error = null;
      model.notice = null;
    }
    render();
    try {
      const setting = projectOrchestrator(await request());
      if (!setting) throw new Error('The service did not say which orchestrator setting is in effect.');
      model.setting = setting;
      model.loaded = true;
      apply(model);
    } catch (error) {
      handleError(error, (described) => { model.error = described; });
    } finally {
      model[flag] = false;
      render();
    }
    if (model.stale && model === getModel()) {
      model.stale = false;
      await refresh();
    }
  }
  const follow = (model) => {
    model.draft = { model: model.setting.model, effort: model.setting.effort };
    model.edited = [];
  };
  // Another tab changed the setting: what is typed here stays, and what was not touched follows,
  // or saving the one field would put the other back to what it was.
  const refresh = () => run('loading', () => api.orchestrator(), (model) => {
    const { draft, edited } = model;
    // The service could not read its config: what it names is a guess, and saving would make it the setting.
    if (draft && model.setting.error && model.setting.source !== 'dashboard') return;
    follow(model);
    for (const field of edited) model.draft[field] = draft[field];
    model.edited = edited;
  }, { quiet: true });

  return {
    /** `keepDraft`: a refresh of a form that may have been edited. */
    loadOrchestrator: ({ keepDraft = false } = {}) => (keepDraft ? refresh() : run('loading', () => api.orchestrator(), follow)),
    editOrchestrator(change) {
      const model = getModel();
      if (!model.draft) return;
      const before = model.draft;
      model.draft = 'model' in change
        ? setOrchestratorModel(before, change.model, getCatalog()) : { ...before, effort: change.effort };
      model.edited = ['model', 'effort'].filter((field) => (
        field in change || model.edited.includes(field) || model.draft[field] !== before[field]));
      model.notice = null;
      render();
    },
    saveOrchestrator() {
      const { draft } = getModel();
      if (orchestratorDraftError(draft, getCatalog())) return undefined;
      return run('saving', () => api.putOrchestrator({ ...draft }), (model) => {
        follow(model);
        model.notice = 'Orchestrator saved. The next review attempt uses it.';
      });
    },
    resetOrchestrator: () => run('saving', () => api.deleteOrchestrator(), (model) => {
      follow(model);
      model.notice = 'Dashboard setting removed. The service is back on its config value.';
    }),
  };
}
