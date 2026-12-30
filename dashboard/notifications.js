/** Notifications: how people are told that a review of their pull request is done.
 *
 *  Everybody sees the GitHub accounts linked to the address they signed in with and
 *  chooses channels and events for them; an admin also sees everybody and enters who
 *  is who. Projection, the drafts and the requests; view-notifications.js renders. */

export const CHANNELS = [
  { id: 'slack', label: 'Slack direct message' },
  { id: 'github', label: 'Mention on the pull request' },
];
export const EVENTS = [
  { id: 'started', label: 'when a review starts' },
  { id: 'done', label: 'when a review is done' },
  { id: 'failed', label: 'when a review could not be finished' },
];
const STATUS_TEXT = {
  queued: 'waiting to be sent',
  sending: 'being sent',
  sent: 'sent',
  failed: 'not delivered',
  unknown: 'sent, but the answer was lost',
  expired: 'too old, not sent',
};
const LOGIN = /^[A-Za-z0-9][A-Za-z0-9-]{0,38}$/;
const SLACK_ID = /^[UW][A-Z0-9]{5,20}$/;
const EMAIL = /^[^@\s<>"',;]{1,64}@[A-Za-z0-9][A-Za-z0-9.-]{0,250}$/;

function text(value, max = 300) {
  return typeof value === 'string' && value !== '' ? value.slice(0, max) : null;
}

function known(list, options) {
  return Array.isArray(list) ? options.map((option) => option.id).filter((id) => list.includes(id)) : [];
}

function projectPerson(raw) {
  if (!raw || typeof raw !== 'object' || typeof raw.login !== 'string' || !LOGIN.test(raw.login)) return null;
  const last = raw.last && typeof raw.last === 'object' ? raw.last : null;
  return {
    login: raw.login,
    chosen: Array.isArray(raw.channels),
    channels: known(Array.isArray(raw.channels) ? raw.channels : raw.reached_on, CHANNELS),
    events: known(raw.events, EVENTS),
    slackKnown: raw.slack_known === true,
    slackId: text(raw.slack_id, 32) || '',
    emails: Array.isArray(raw.emails) ? raw.emails.filter((item) => typeof item === 'string') : [],
    last: last ? { status: text(last.status, 32), channel: text(last.channel, 32), event: text(last.event, 32), error: text(last.error), at: text(last.updated_at, 64) } : null,
  };
}

export function projectNotifications(payload) {
  const raw = payload && typeof payload === 'object' ? payload : {};
  const people = (list) => (Array.isArray(list) ? list.map(projectPerson).filter(Boolean) : []);
  return {
    enabled: raw.enabled === true,
    slackReady: raw.slack_ready === true,
    mine: people(raw.mine),
    people: Array.isArray(raw.people) ? people(raw.people) : null,
  };
}

export function describeLast(last) {
  if (!last) return 'No message yet.';
  const label = STATUS_TEXT[last.status] || last.status || 'unknown';
  return `Last message (${last.channel === 'github' ? 'pull request' : 'Slack'}): ${label}${last.error ? `. ${last.error}` : ''}`;
}

export function describeChannels(person) {
  const labels = CHANNELS.filter((channel) => person.channels.includes(channel.id)).map((channel) => channel.label);
  return labels.length > 0 ? labels.join(', ') : 'nothing';
}

/** The admin's form -> the request, or why the server would refuse it. */
export function personRequest(form) {
  const login = String(form.login || '').trim().replace(/^@/, '');
  if (!LOGIN.test(login)) return { error: 'Enter the GitHub login of the person.' };
  const slackId = String(form.slackId || '').trim();
  if (slackId !== '' && !SLACK_ID.test(slackId)) return { error: 'A Slack member ID looks like U0123ABCD (Slack profile, Copy member ID).' };
  const emails = String(form.emails || '').split(/[\s,;]+/).filter((item) => item !== '');
  const wrong = emails.find((item) => !EMAIL.test(item));
  if (wrong) return { error: `"${wrong}" is no address.` };
  if (emails.length > 5) return { error: 'No more than 5 addresses.' };
  return { login, body: { slack_id: slackId, emails } };
}

export function emptyNotificationsModel() {
  return { data: null, loaded: false, loading: false, saving: false, error: null, notice: null, form: { login: '', slackId: '', emails: '' }, drafts: {} };
}

/** What a person's boxes show: what was ticked and not saved yet, else what applies. */
export function draftOf(model, person) {
  return model.drafts[person.login] || { channels: person.channels, events: person.events };
}

export function createNotificationsHandlers({ getModel, api, render, handleError }) {
  async function run(flag, request, notice) {
    const model = getModel();
    if (model.loading || model.saving) return false;
    model[flag] = true;
    model.error = null;
    model.notice = null;
    render();
    let done = false;
    try {
      model.data = projectNotifications(await request());
      model.loaded = true;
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

  return {
    loadNotifications: () => run('loading', () => api.notifications(), null),
    toggle(person, key, id, on) {
      const model = getModel();
      const draft = draftOf(model, person);
      const list = draft[key].filter((item) => item !== id);
      model.drafts[person.login] = { ...draft, [key]: on ? [...list, id] : list };
      render();
    },
    async save(person) {
      const model = getModel();
      const draft = draftOf(model, person);
      const done = await run('saving', () => api.putNotifications(person.login, { channels: draft.channels, events: draft.events }), `Saved for ${person.login}.`);
      if (done) delete model.drafts[person.login];
      render();
    },
    sendTest: (person) => run('saving', () => api.testNotification(person.login), `A test message for ${person.login} is on its way. It arrives within a few seconds; load the page again to see what became of it.`),
    editForm(change) {
      Object.assign(getModel().form, change);  // no render: it would replace the field while somebody types
    },
    pick(person) {
      getModel().form = { login: person.login, slackId: person.slackId, emails: person.emails.join(', ') };
      render();
    },
    async savePerson() {
      const model = getModel();
      const asked = personRequest(model.form);
      if (asked.error) {
        model.error = { title: asked.error };
        render();
        return;
      }
      const done = await run('saving', () => api.putNotifications(asked.login, asked.body), `Saved ${asked.login}.`);
      if (done) model.form = { login: '', slackId: '', emails: '' };
      render();
    },
    removePerson: (person) => run('saving', () => api.deleteNotifications(person.login), `Removed what was saved for ${person.login}.`),
  };
}
