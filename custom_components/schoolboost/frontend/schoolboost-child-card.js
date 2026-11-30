/* schoolboost child card.
 *
 * One card per child: class, today's timetable (current lesson highlighted,
 * past ones dimmed), open sick leaves, upcoming events and the next
 * holidays. It only reads entities of the schoolboost integration and the
 * calendar API; it never calls schoolboost itself.
 *
 * Entities are found through the registry, not by entity_id: the child's
 * device (config `device`) holds the child sensors, and the account device
 * of the same config entry holds holidays, sick leaves and the calendar.
 * Each is identified by its translation_key, so renamed entities still work.
 */

const DOMAIN = "schoolboost";
const CARD_TYPE = "schoolboost-child-card";
const EVENTS_REFRESH_MS = 15 * 60 * 1000;

const STRINGS = {
  de: {
    today: "Heute",
    free_today: "Heute schulfrei",
    next_lesson: "Nächste Stunde",
    lessons: (n) => (n === 1 ? "1 Stunde" : `${n} Stunden`),
    sick: "Krankmeldung",
    events: "Termine",
    no_events: "Keine Termine",
    holidays: "Ferien",
    in_days: (n) => (n === 0 ? "ab heute" : n === 1 ? "ab morgen" : `in ${n} Tagen`),
    until: "bis",
    no_device: "Bitte im Karten-Editor ein Kind auswählen.",
    not_found: "Kind nicht gefunden – ist die schoolboost-Integration eingerichtet?",
    unavailable: "Daten derzeit nicht verfügbar",
    timetable: "Stundenplan",
    not_released: "Von der Schule derzeit nicht für Eltern freigegeben",
    device: "Kind",
    title: "Titel (optional)",
    hide_sick: "Krankmeldungen ausblenden",
    hide_events: "Termine ausblenden",
    hide_holidays: "Ferien ausblenden",
    max_events: "Anzahl Termine",
    days: "Termine der nächsten … Tage",
    subject_display: "Fach anzeigen als",
    subject_name: "Name",
    subject_short: "Kürzel",
    subject_both: "Name und Kürzel",
    picker: "Stundenplan, Krankmeldungen, Termine und Ferien je Kind (schoolboost).",
  },
  en: {
    today: "Today",
    free_today: "No school today",
    next_lesson: "Next lesson",
    lessons: (n) => (n === 1 ? "1 lesson" : `${n} lessons`),
    sick: "Sick leave",
    events: "Events",
    no_events: "No events",
    holidays: "Holidays",
    in_days: (n) => (n === 0 ? "from today" : n === 1 ? "from tomorrow" : `in ${n} days`),
    until: "until",
    no_device: "Please pick a child in the card editor.",
    not_found: "Child not found – is the schoolboost integration set up?",
    unavailable: "Data currently unavailable",
    timetable: "Timetable",
    not_released: "Not released to parents by the school at the moment",
    device: "Child",
    title: "Title (optional)",
    hide_sick: "Hide sick leaves",
    hide_events: "Hide events",
    hide_holidays: "Hide holidays",
    max_events: "Number of events",
    days: "Events of the next … days",
    subject_display: "Show subject as",
    subject_name: "Name",
    subject_short: "Short name",
    subject_both: "Name and short name",
    picker: "Timetable, sick leaves, events and holidays per child (schoolboost).",
  },
};

function langOf(hass) {
  const raw = hass?.locale?.language || hass?.language || document.documentElement.lang || "en";
  return raw.split("-")[0].toLowerCase();
}

function strings(hass) {
  return STRINGS[langOf(hass)] || STRINGS.en;
}

function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function usable(state) {
  return state && state.state !== "unavailable" && state.state !== "unknown";
}

function minutes(hhmm) {
  const m = /^(\d{1,2}):(\d{2})/.exec(hhmm || "");
  return m ? Number(m[1]) * 60 + Number(m[2]) : null;
}

function startOfDay(date) {
  const d = new Date(date);
  d.setHours(0, 0, 0, 0);
  return d;
}

function parseDay(value) {
  // "2027-01-06" is a local calendar date, not UTC midnight.
  if (typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value)) {
    const [y, m, d] = value.split("-").map(Number);
    return new Date(y, m - 1, d);
  }
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

// Toggles are "hide_*" (default off): the editor shows a missing key as
// off, so off must mean the default behaviour.
const DEFAULTS = {
  hide_sick: false,
  hide_events: false,
  hide_holidays: false,
  max_events: 3,
  days: 14,
  subject_display: "name",
};

const STYLE = `
  :host { display: block; }
  ha-card { padding: 16px; }
  .header { display: flex; align-items: center; gap: 12px; margin-bottom: 8px; }
  .header ha-icon { color: var(--state-icon-color, var(--primary-color)); }
  .name { flex: 1; min-width: 0; font-size: 1.2em; font-weight: 500;
          white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .chip { border-radius: 999px; padding: 2px 10px; font-size: 0.85em; font-weight: 500; white-space: nowrap;
          background: var(--secondary-background-color); color: var(--primary-text-color); }
  .label { display: flex; justify-content: space-between; gap: 8px; color: var(--secondary-text-color);
           font-size: 0.8em; font-weight: 500; text-transform: uppercase; letter-spacing: 0.05em; margin: 14px 0 6px; }
  .label .meta { text-transform: none; letter-spacing: normal; font-weight: normal; }
  .lessons { display: flex; flex-direction: column; gap: 2px; }
  .lesson { display: grid; grid-template-columns: 1.6em 5.6em 1fr; gap: 8px; align-items: baseline;
            padding: 6px 8px; border-radius: 10px; }
  .lesson.past { opacity: 0.45; }
  .lesson.now { background: rgba(var(--rgb-primary-color, 3, 169, 244), 0.14); }
  .lesson.now .subject { font-weight: 600; }
  .period { color: var(--secondary-text-color); text-align: right; font-variant-numeric: tabular-nums; }
  .time { color: var(--secondary-text-color); font-variant-numeric: tabular-nums; font-size: 0.9em; }
  .what { min-width: 0; }
  .subject { font-weight: 500; }
  .short { margin-left: 6px; font-size: 0.8em; color: var(--secondary-text-color); }
  .who { display: block; font-size: 0.8em; color: var(--secondary-text-color);
         white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .line { display: flex; align-items: center; gap: 10px; padding: 4px 0; }
  .line ha-icon { --mdc-icon-size: 20px; color: var(--secondary-text-color); flex: none; }
  .line .text { flex: 1; min-width: 0; }
  .line .sub { display: block; font-size: 0.85em; color: var(--secondary-text-color); }
  .sick { border-radius: 10px; padding: 8px 10px; margin-top: 4px;
          background: rgba(var(--rgb-warning-color, 255, 166, 0), 0.15); }
  .sick ha-icon { color: var(--warning-color, #ffa600); }
  .muted { color: var(--secondary-text-color); font-size: 0.9em; padding: 4px 0; }
  .when { font-variant-numeric: tabular-nums; white-space: nowrap; color: var(--secondary-text-color); font-size: 0.9em; }
`;

class SchoolboostChildCard extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._signature = null;
    this._events = null;
    this._eventsKey = null;
    this._eventsAt = 0;
  }

  setConfig(config) {
    if (!config) throw new Error("Invalid configuration");
    this._config = { ...DEFAULTS, ...config };
    for (const part of ["sick", "events", "holidays"]) {
      // Early configs used show_* (true by default).
      if (config[`show_${part}`] === false && config[`hide_${part}`] === undefined) {
        this._config[`hide_${part}`] = true;
      }
    }
    this._signature = null;
    this._events = null;
    this._eventsKey = null;
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    this._render();
  }

  connectedCallback() {
    // Lessons pass by the minute; re-render even without state changes.
    this._timer = window.setInterval(() => {
      this._signature = null;
      this._render();
    }, 60 * 1000);
  }

  disconnectedCallback() {
    window.clearInterval(this._timer);
  }

  getCardSize() {
    return 6;
  }

  getGridOptions() {
    return { columns: 12, min_columns: 6, rows: "auto" };
  }

  static getConfigForm() {
    return {
      schema: [
        {
          name: "device",
          required: true,
          selector: { device: { filter: { integration: DOMAIN, model: "Kind" } } },
        },
        { name: "title", selector: { text: {} } },
        {
          name: "subject_display",
          selector: {
            select: {
              mode: "dropdown",
              options: ["name", "short", "both"].map((value) => ({
                value,
                label: strings(document.querySelector("home-assistant")?.hass)[`subject_${value}`],
              })),
            },
          },
        },
        {
          type: "grid",
          name: "",
          schema: [
            { name: "hide_sick", selector: { boolean: {} } },
            { name: "hide_events", selector: { boolean: {} } },
            { name: "hide_holidays", selector: { boolean: {} } },
          ],
        },
        {
          type: "grid",
          name: "",
          schema: [
            { name: "max_events", selector: { number: { min: 1, max: 10, mode: "box" } } },
            { name: "days", selector: { number: { min: 1, max: 90, mode: "box" } } },
          ],
        },
      ],
      computeLabel: (schema) => {
        const t = strings(document.querySelector("home-assistant")?.hass);
        return typeof t[schema.name] === "string" ? t[schema.name] : undefined;
      },
    };
  }

  static getStubConfig(hass) {
    const device = Object.values(hass.devices || {}).find(
      (d) => d.model === "Kind" && (d.identifiers || []).some(([domain]) => domain === DOMAIN),
    );
    return {
      device: device ? device.id : "",
      subject_display: DEFAULTS.subject_display,
      max_events: DEFAULTS.max_events,
      days: DEFAULTS.days,
    };
  }

  // --- data -------------------------------------------------------------

  _model() {
    const hass = this._hass;
    const device = hass.devices?.[this._config.device];
    if (!device) return null;
    const ident = (device.identifiers || []).find(
      ([domain, id]) => domain === DOMAIN && String(id).includes("_child_"),
    );
    if (!ident) return null;
    const [entryId, childId] = String(ident[1]).split("_child_");
    const accountIds = new Set(
      Object.values(hass.devices)
        .filter((d) => (d.identifiers || []).some(([dom, id]) => dom === DOMAIN && id === entryId))
        .map((d) => d.id),
    );
    const child = {};
    const account = {};
    for (const entry of Object.values(hass.entities || {})) {
      if (entry.platform !== DOMAIN || !entry.translation_key) continue;
      if (entry.device_id === device.id) child[entry.translation_key] = entry.entity_id;
      else if (accountIds.has(entry.device_id)) account[entry.translation_key] = entry.entity_id;
    }
    return {
      name: device.name_by_user || device.name || "",
      childId,
      child,
      account,
    };
  }

  _state(entityId) {
    return entityId ? this._hass.states[entityId] : undefined;
  }

  _maybeFetchEvents(calendarId) {
    if (this._config.hide_events || !calendarId) return;
    const key = `${calendarId}|${this._config.days}`;
    const now = Date.now();
    if (this._eventsKey === key && now - this._eventsAt < EVENTS_REFRESH_MS) return;
    this._eventsKey = key;
    this._eventsAt = now;
    const start = startOfDay(new Date());
    const end = new Date(start.getTime() + Number(this._config.days) * 86400000);
    this._hass
      .callApi(
        "GET",
        `calendars/${calendarId}?start=${encodeURIComponent(start.toISOString())}&end=${encodeURIComponent(end.toISOString())}`,
      )
      .then(
        (events) => {
          this._events = Array.isArray(events) ? events : [];
          this._signature = null;
          this._render();
        },
        () => {
          this._eventsAt = 0; // retry on the next update
        },
      );
  }

  // --- formatting --------------------------------------------------------

  _fmtDate(date, opts) {
    return date.toLocaleDateString(langOf(this._hass), opts);
  }

  _fmtTime(date) {
    return date.toLocaleTimeString(langOf(this._hass), { hour: "2-digit", minute: "2-digit" });
  }

  _subject(lesson) {
    const mode = this._config.subject_display;
    const name = lesson.subject;
    const short = lesson.subject_short;
    if (mode === "short") return esc(short || name || "–");
    if (mode === "both" && short && short !== name) {
      return `${esc(name || short)}<span class="short">${esc(short)}</span>`;
    }
    return esc(name || short || "–");
  }

  // --- rendering ---------------------------------------------------------

  _render() {
    if (!this._config || !this._hass) return;
    const t = strings(this._hass);
    if (!this._config.device) return this._paint(`<div class="muted">${esc(t.no_device)}</div>`);
    const model = this._model();
    if (!model) return this._paint(`<div class="muted">${esc(t.not_found)}</div>`);
    this._maybeFetchEvents(model.account.calendar);

    const ids = [...Object.values(model.child), model.account.next_holiday, model.account.sick_leaves_open];
    const signature = JSON.stringify([
      model.name,
      this._config,
      langOf(this._hass),
      ids.map((id) => this._state(id)?.last_updated),
      this._events,
    ]);
    if (signature === this._signature) return;
    this._signature = signature;

    const parts = [this._header(model, t), this._today(model, t)];
    if (!this._config.hide_sick) parts.push(this._sick(model, t));
    if (!this._config.hide_events) parts.push(this._eventList(t));
    if (!this._config.hide_holidays) parts.push(this._holidays(model, t));
    this._paint(parts.join(""));
  }

  _paint(body) {
    this.shadowRoot.innerHTML = `<style>${STYLE}</style><ha-card>${body}</ha-card>`;
  }

  _header(model, t) {
    const cls = this._state(model.child.class);
    const chips = [];
    if (usable(cls)) {
      chips.push(`<span class="chip">${esc(cls.state)}</span>`);
      if (cls.attributes.ogs) chips.push(`<span class="chip">OGS</span>`);
    }
    return `<div class="header"><ha-icon icon="mdi:school-outline"></ha-icon>
      <div class="name">${esc(this._config.title || model.name)}</div>${chips.join("")}</div>`;
  }

  _today(model, t) {
    const today = this._state(model.child.lessons_today);
    if (today?.attributes?.timetable_released === false) {
      return `<div class="label"><span>${esc(t.timetable)}</span></div>
        <div class="line"><ha-icon icon="mdi:eye-off-outline"></ha-icon>
        <span class="text muted">${esc(t.not_released)}</span></div>`;
    }
    if (!usable(today)) return `<div class="muted">${esc(t.unavailable)}</div>`;
    const lessons = Array.isArray(today.attributes.lessons) ? today.attributes.lessons : [];
    const now = new Date();
    const nowMin = now.getHours() * 60 + now.getMinutes();
    if (!lessons.length) {
      return `<div class="label"><span>${esc(t.free_today)}</span></div>${this._nextLesson(model, t)}`;
    }
    const first = lessons.find((l) => l.start)?.start;
    const last = [...lessons].reverse().find((l) => l.end)?.end;
    const rows = lessons
      .map((l) => {
        const start = minutes(l.start);
        const end = minutes(l.end);
        const state = end !== null && end <= nowMin ? "past" : start !== null && start <= nowMin ? "now" : "";
        const who = [l.teacher, l.room].filter(Boolean).join(" · ");
        return `<div class="lesson ${state}">
          <span class="period">${esc(l.period ?? "")}</span>
          <span class="time">${esc(l.start || "")}${l.end ? `–${esc(l.end)}` : ""}</span>
          <span class="what"><span class="subject">${this._subject(l)}</span>${who ? `<span class="who" title="${esc(who)}">${esc(who)}</span>` : ""}</span>
        </div>`;
      })
      .join("");
    const done = minutes(last) !== null && minutes(last) <= nowMin;
    const meta = [first && last ? `${first}–${last}` : "", t.lessons(lessons.length)].filter(Boolean).join(" · ");
    return `<div class="label"><span>${esc(t.today)}</span><span class="meta">${esc(meta)}</span></div>
      <div class="lessons">${rows}</div>${done ? this._nextLesson(model, t) : ""}`;
  }

  _nextLesson(model, t) {
    const next = this._state(model.child.next_lesson);
    if (!usable(next) || !next.attributes.start) return "";
    const start = new Date(next.attributes.start);
    if (Number.isNaN(start.getTime())) return "";
    const day = this._fmtDate(start, { weekday: "short", day: "numeric", month: "numeric" });
    return `<div class="line"><ha-icon icon="mdi:clock-outline"></ha-icon>
      <span class="text">${esc(t.next_lesson)}: ${esc(next.state)}
      <span class="sub">${esc(day)}, ${esc(this._fmtTime(start))}</span></span></div>`;
  }

  _sick(model, t) {
    const sensor = this._state(model.account.sick_leaves_open);
    const items = usable(sensor) && Array.isArray(sensor.attributes.items) ? sensor.attributes.items : [];
    // Shape not verified yet: an item belongs to this child if it mentions
    // the child's id anywhere.
    const mine = items.filter((item) => JSON.stringify(item).includes(model.childId));
    if (!mine.length) return "";
    return mine
      .map((item) => {
        const range = this._range(item);
        return `<div class="line sick"><ha-icon icon="mdi:emoticon-sick-outline"></ha-icon>
          <span class="text">${esc(t.sick)}${range ? `<span class="sub">${esc(range)}</span>` : ""}</span></div>`;
      })
      .join("");
  }

  _range(item) {
    const pick = (...keys) => {
      for (const key of keys) if (item[key]) return parseDay(item[key]);
      return null;
    };
    const from = pick("startDate", "from", "start", "date");
    const to = pick("endDate", "to", "end", "until");
    const fmt = (d) => this._fmtDate(d, { weekday: "short", day: "numeric", month: "numeric" });
    if (from && to && from.toDateString() !== to.toDateString()) return `${fmt(from)} – ${fmt(to)}`;
    return from ? fmt(from) : "";
  }

  _eventList(t) {
    if (this._events === null) return "";
    const events = this._events.slice(0, Number(this._config.max_events) || DEFAULTS.max_events);
    const body = events.length
      ? events
          .map((ev) => {
            const allDay = Boolean(ev.start?.date);
            const start = parseDay(ev.start?.date || ev.start?.dateTime);
            if (!start) return "";
            const day = { weekday: "short", day: "numeric", month: "numeric" };
            let when;
            if (start < startOfDay(new Date())) {
              // Already running (multi-day): show when it ends. All-day
              // ends are exclusive -> the day before is the last day.
              let end = parseDay(ev.end?.date || ev.end?.dateTime);
              if (end && allDay) end = new Date(end.getTime() - 86400000);
              when = end ? `${t.until} ${this._fmtDate(end, day)}` : "";
            } else {
              when = this._fmtDate(start, day);
              if (!allDay) when += `, ${this._fmtTime(start)}`;
            }
            return `<div class="line"><ha-icon icon="mdi:calendar"></ha-icon>
              <span class="text">${esc(ev.summary || "")}${ev.location ? `<span class="sub">${esc(ev.location)}</span>` : ""}</span>
              <span class="when">${esc(when)}</span></div>`;
          })
          .join("")
      : `<div class="muted">${esc(t.no_events)}</div>`;
    return `<div class="label"><span>${esc(t.events)}</span></div>${body}`;
  }

  _holidays(model, t) {
    const sensor = this._state(model.account.next_holiday);
    if (!usable(sensor)) return "";
    const start = new Date(sensor.state);
    if (Number.isNaN(start.getTime())) return "";
    const end = parseDay(sensor.attributes.end);
    const days = Math.round((startOfDay(start) - startOfDay(new Date())) / 86400000);
    const fmt = (d) => this._fmtDate(d, { day: "numeric", month: "numeric" });
    const range = end ? `${fmt(start)} – ${fmt(end)}` : fmt(start);
    return `<div class="label"><span>${esc(t.holidays)}</span></div>
      <div class="line"><ha-icon icon="mdi:beach"></ha-icon>
      <span class="text">${esc(sensor.attributes.name || t.holidays)}<span class="sub">${esc(range)}</span></span>
      <span class="when">${esc(days >= 0 ? t.in_days(days) : `${t.until} ${end ? fmt(end) : ""}`)}</span></div>`;
  }
}

// Defined once the frontend itself is defined: HA swaps in a scoped custom
// element registry, definitions made earlier would be lost ("Configuration
// error"). Loaded both as Lovelace resource and extra module -> guarded.
window.customElements.whenDefined("home-assistant").then(() => {
  if (!window.customElements.get(CARD_TYPE)) {
    window.customElements.define(CARD_TYPE, SchoolboostChildCard);
  }
});

window.customCards = window.customCards || [];
if (!window.customCards.some((card) => card.type === CARD_TYPE)) {
  window.customCards.push({
    type: CARD_TYPE,
    name: "schoolboost – Kind",
    description: strings(null).picker,
    preview: true,
    documentationURL: "https://github.com/olli-dot-dev/ha-schoolboost",
  });
}
