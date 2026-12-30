/** The Memory page: what the orchestrator keeps about each repository, pages and reviewers it made.
 *
 *  Everybody signed in reads it; an admin corrects a page, deletes one, or switches a
 *  reviewer off. Projection, the draft and the requests; view-memory.js renders. */

const PAGE = /^[a-z0-9](?:[a-z0-9-]{0,58}[a-z0-9])?$/;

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
  return list(payload && payload.repositories, (item) => ({ repo: text(item.repo, 140), pages: count(item.pages), reviewers: count(item.reviewers) }))
    .filter((item) => item.repo !== '');
}

export function projectMemory(payload) {
  const raw = payload && typeof payload === 'object' ? payload : {};
  const limits = raw.limits && typeof raw.limits === 'object' ? raw.limits : {};
  const changed = (item) => ({ pr: count(item.pr) || null, at: text(item.updated_at, 64), by: text(item.updated_by, 254) });
  return {
    repo: text(raw.repo, 140),
    pages: list(raw.pages, (item) => ({ page: text(item.page, 64), hook: text(item.hook, 400), text: text(item.text, 20000), ...changed(item) })),
    reviewers: list(raw.reviewers, (item) => ({
      id: text(item.id, 64), subject: text(item.subject, 400), instructions: text(item.instructions, 20000), enabled: item.enabled === true, uses: count(item.uses), ...changed(item),
    })),
    log: list(raw.log, (item) => ({ page: text(item.page, 80), action: text(item.action, 32), why: text(item.why, 400), ...changed(item) })),
    limits: { pages: count(limits.pages), hook: count(limits.hook), text: count(limits.text), reviewers: count(limits.reviewers) },
  };
}

/** Why the server would refuse the page as typed, or null. */
export function pageError(draft, limits) {
  if (!PAGE.test(draft.page)) return 'The name has up to 60 lower-case letters, digits and hyphens, such as test-layout.';
  if (draft.hook.trim() === '' || draft.hook.trim().length > limits.hook) return `The line for the index has 1 to ${limits.hook} characters.`;
  if (draft.text.trim() === '' || draft.text.trim().length > limits.text) return `The text has 1 to ${limits.text} characters.`;
  return null;
}

/** The repository to open first: the one shown before, else the first that has something, else the first. */
export function firstRepository(repositories, current) {
  const known = repositories.find((item) => item.repo === current);
  return (known || repositories.find((item) => item.pages + item.reviewers > 0) || repositories[0] || { repo: '' }).repo;
}

export function emptyMemoryModel() {
  return { repositories: [], repo: '', data: null, loading: false, saving: false, error: null, notice: null, draft: null };
}

export function createMemoryHandlers({ getModel, api, render, handleError }) {
  async function run(flag, work, notice = null) {
    const model = getModel();
    if (model.loading || model.saving) return false;
    model[flag] = true;
    model.error = null;
    model.notice = null;
    render();
    let done = false;
    try {
      await work(model);
      model.notice = notice;
      done = true;
    } catch (error) {
      handleError(error, (described) => { model.error = described; });
    } finally {
      model[flag] = false;
      render();
    }
    return done;
  }
  const change = (request, notice) => run('saving', async (model) => { model.data = projectMemory(await request(model.repo)); }, notice);

  return {
    loadMemory: () => run('loading', async (model) => {
      model.repositories = projectRepositories(await api.memoryRepositories());
      model.repo = firstRepository(model.repositories, model.repo);
      model.data = model.repo ? projectMemory(await api.memory(model.repo)) : null;
    }),
    chooseRepository: (repo) => run('loading', async (model) => {
      model.repo = repo;
      model.draft = null;
      model.data = null;
      model.data = projectMemory(await api.memory(repo));
    }),
    edit(page) {
      const model = getModel();
      model.draft = page ? { page: page.page, hook: page.hook, text: page.text, known: true } : { page: '', hook: '', text: '', known: false };
      render();
    },
    type(field, value) {
      Object.assign(getModel().draft, { [field]: value });  // no render: it would replace the field while somebody types
    },
    cancel() {
      getModel().draft = null;
      render();
    },
    async save() {
      const model = getModel();
      const { page, hook, text: body } = model.draft;
      const wrong = pageError(model.draft, model.data.limits);
      if (wrong) {
        model.error = { title: wrong };
        render();
        return;
      }
      if (await change((repo) => api.putMemoryPage(repo, page, { hook: hook.trim(), text: body.trim() }), `Saved ${page}. The next review of this repository reads it.`)) model.draft = null;
      render();
    },
    remove: (page) => change((repo) => api.deleteMemoryPage(repo, page.page), `Deleted ${page.page}.`),
    switchReviewer: (reviewer, on) => change((repo) => api.switchReviewer(repo, reviewer.id, on), `${reviewer.id} is ${on ? 'offered in later reviews again' : 'switched off; the orchestrator cannot bring it back'}.`),
    removeReviewer: (reviewer) => change((repo) => api.deleteReviewer(repo, reviewer.id), `Deleted ${reviewer.id}.`),
  };
}
