/** Notifications: how you are told that a review of your pull request is done.
 *
 *  Everybody chooses channels and events for the GitHub accounts linked to the address
 *  they signed in with; an admin also sees how everybody else is told, and what became of
 *  the last message. Projection, drafts and requests; view-notifications.js renders. */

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
  unknown: 'nobody knows whether it arrived; it is not sent again',
  dropped: 'not sent',
  expired: 'too old, not sent',
};
const LOGIN = /^[A-Za-z0-9][A-Za-z0-9-]{0,38}$/;

function text(value, max = 300) {
  return typeof value === 'string' && value !== '' ? value.slice(0, max) : null;
}

function known(list, options) {
  return Array.isArray(list) ? options.map((option) => option.id).filter((id) => list.includes(id)) : [];
}

function projectPerson(raw) {
  if (!raw || typeof raw !== 'object' || !Number.isInteger(raw.id) || typeof raw.login !== 'string' || !LOGIN.test(raw.login)) return null;
  const last = raw.last && typeof raw.last === 'object' ? raw.last : null;
  return {
    id: raw.id,
    login: raw.login,
    chosen: Array.isArray(raw.channels),
    channels: known(Array.isArray(raw.channels) ? raw.channels : raw.reached_on, CHANNELS),
    events: known(raw.events, EVENTS),
    slackBy: text(raw.slack_by, 32),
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
  const label = Object.hasOwn(STATUS_TEXT, last.status || '') ? STATUS_TEXT[last.status] : last.status || 'unknown';
  return `Last message (${last.channel === 'github' ? 'pull request' : 'Slack'}): ${label}${last.error ? `. ${last.error}` : ''}`;
}

export function describeChannels(person) {
  const labels = CHANNELS.filter((channel) => person.channels.includes(channel.id)).map((channel) => channel.label);
  return labels.length > 0 ? labels.join(', ') : 'nothing';
}

export function emptyNotificationsModel() {
  return { data: null, loading: false, again: false, saving: false, error: null, notice: null, drafts: new Map() };
}

/** What a person's boxes show: what was ticked and not saved yet, else what applies. */
export function draftOf(model, person) {
  return { channels: person.channels, events: person.events, ...model.drafts.get(person.id) };
}

export function createNotificationsHandlers({ getModel, api, render, handleError }) {
  /** What applies now. One that is asked for while another is on its way is made after it: that one may be older. */
  async function load() {
    const model = getModel();
    if (model.loading) {
      model.again = true;
      render();
      return;
    }
    model.loading = true;
    render();
    do {
      model.again = false;
      try {
        model.data = projectNotifications(await api.notifications());
      } catch (error) {
        handleError(error, (described) => { model.error = described; });
      }
    } while (model.again);
    model.loading = false;
    render();
  }

  /** Change something, then read what applies. A read that fails leaves the notice: the change was made. */
  async function change(request, notice) {
    const model = getModel();
    if (model.saving) return false;
    Object.assign(model, { saving: true, error: null, notice: null });
    render();
    let done = false;
    try {
      await request();
      model.notice = notice;
      done = true;
    } catch (error) {
      handleError(error, (described) => { model.error = described; });
    }
    model.saving = false;
    return done;
  }

  return {
    loadNotifications() {
      Object.assign(getModel(), { error: null, notice: null });
      return load();
    },
    toggle(person, key, id, on) {
      const model = getModel();
      const list = draftOf(model, person)[key].filter((item) => item !== id);
      model.drafts.set(person.id, { ...model.drafts.get(person.id), [key]: on ? [...list, id] : list });
      render();
    },
    /** Only what was touched is sent: a box that shows the default must not become a choice by saving another one. */
    async save(person) {
      const model = getModel();
      const draft = model.drafts.get(person.id);
      if (!draft) return;
      if (await change(() => api.putNotifications(person.id, draft), `Saved for ${person.login}.`)) model.drafts.delete(person.id);
      await load();
    },
    async sendTest(person) {
      await change(() => api.testNotification(person.id), `A test message for ${person.login} is on its way. It arrives within a few seconds; load the page again to see what became of it.`);
      await load();
    },
  };
}
