/** The Memory page: what the orchestrator keeps about each repository, pages and reviewers it made.
 *
 *  Everybody signed in reads it; an admin deletes something or switches a reviewer
 *  off. Projection, state and requests; view-memory.js renders. */

export const MEMORY_EVENT_KIND = 'memory_updated';

function text(value, max) {
  return typeof value === 'string' ? value.slice(0, max) : '';
}

function count(value) {
  return Number.isInteger(value) && value >= 0 ? value : 0;
}

function list(value, project) {
  return Array.isArray(value) ? value.filter((item) => item && typeof item === 'object').map(project) : [];
}

export function projectRepositories(payload) {
  return list(payload && payload.repositories, (item) => ({
    id: count(item.repo_id), repo: text(item.repo, 200), pages: count(item.pages), reviewers: count(item.reviewers),
  })).filter((item) => item.id > 0);
}

export function projectMemory(payload) {
  const raw = payload && typeof payload === 'object' ? payload : {};
  const limits = raw.limits && typeof raw.limits === 'object' ? raw.limits : {};
  const entry = (item) => ({ kind: text(item.kind, 16), name: text(item.name, 80), pr: count(item.pr) || null, at: text(item.updated_at, 64), by: text(item.updated_by, 254) });
  const notes = list(raw.notes, (item) => ({
    ...entry(item), hook: text(item.hook, 400), text: text(item.text, 20000), revision: count(item.revision), enabled: item.enabled === true, uses: count(item.uses),
  }));
  return {
    id: count(raw.repo_id),
    pages: notes.filter((item) => item.kind === 'page'),
    reviewers: notes.filter((item) => item.kind === 'reviewer'),
    log: list(raw.log, (item) => ({ ...entry(item), action: text(item.action, 32), why: text(item.why, 400) })),
    limits: { pages: count(limits.pages), reviewers: count(limits.reviewers) },
  };
}

export function emptyMemoryModel() {
  return { repositories: [], id: 0, data: null, asked: 0, loaded: false, busy: false, error: null, notice: null };
}

/** `data` is always of the repository `id` names, and the newest that was asked for: every request takes
 *  a number, and what comes back for one that is not the last any more is dropped. */
export function createMemoryHandlers({ getModel, api, render, handleError }) {
  async function run(work, { always = false } = {}) {
    const model = getModel();
    model.asked += 1;
    const { asked } = model;
    const current = () => getModel() === model && model.asked === asked;
    try {
      await work(model, current);
      if (current()) model.error = null;
    } catch (error) {
      if (!always && !current()) return;
      model.notice = null;
      handleError(error, (described) => { model.error = described; });
    }
  }

  async function read(model, id, current) {
    if (model.id !== id) model.data = null;
    model.id = id;
    const data = id ? projectMemory(await api.memory(id)) : null;
    if (current()) model.data = data;
  }

  async function load() {
    await run(async (model, current) => {
      const repositories = projectRepositories(await api.memoryRepositories());
      if (!current()) return;
      model.repositories = repositories;
      const known = model.repositories.some((item) => item.id === model.id);
      await read(model, known ? model.id : (model.repositories[0] || { id: 0 }).id, current);
      model.loaded = true;
    });
    render();
  }

  return {
    /** On every visit, and when a review has written something. */
    loadMemory: load,
    async chooseRepository(id) {
      getModel().notice = null;
      const reading = run((model, current) => read(model, id, current));
      render();
      await reading;
      render();
    },
    /** `change` is delete, switch on or switch off; refused when the note is not the one shown any more. */
    async change(note, change) {
      const model = getModel();
      if (model.busy) return;
      const { id } = model;
      model.busy = true;
      model.notice = null;
      render();
      await run(async (_, current) => {
        const data = projectMemory(await api.changeMemory(id, note, change));
        if (current()) model.data = data;
        model.notice = { delete: `Deleted ${note.name}.`, 'switch on': `${note.name} is offered in later reviews again.` }[change]
          || `${note.name} is switched off. The orchestrator cannot bring it back.`;
      }, { always: true });  // whether it was refused is about the change, not about what is shown
      model.busy = false;
      render();
      const { error, notice } = model;
      await load();  // the counts, and after a refusal what is there now
      Object.assign(model, { error: model.error || error, notice });
      render();
    },
  };
}
