# ha-schoolboost – Home Assistant Custom Integration (HACS)

Inoffizielle, **rein lesende** Integration für die Schul-/Eltern-Plattform **schoolboost** (`https://schule.schoolboost.de`). Zielgruppe: Eltern. Fokus: **neue Chat-/Kanal-Nachrichten** (Elternbriefe kommen als Kanalnachrichten), daneben Mitteilungen, Stundenplan, Krankmeldungen, Termine, Ferien.

Repo: `olli-dot-dev/ha-schoolboost` (vorerst **privat**). Domain: `schoolboost`. Sprache der UI: Deutsch (`translations/de.json`) + Englisch (`en.json`).

---

## 0. Harte Regeln (nicht verhandelbar)

1. **Nur lesen.** Es werden ausschließlich die in Abschnitt 3 als „lesend“ markierten Prozeduren aufgerufen. **Niemals** `message/markMessagesAsRead`, `notifications/markRead`, `notifications/markAllRead` oder irgendeine Mutation. Der Lesestatus in der App darf sich durch die Integration nicht ändern (verifiziert: `chat/getMyChats` und `message/getMessages` ändern `unreadCount` nicht).
2. **Niemals als „online“ erscheinen.** Siehe Abschnitt 5 (WebSocket-Stealth). Im Zweifel lieber ein Event weniger als ein Presence-Signal mehr.
3. **Jede HTTP-Fehlerantwort pausiert die Integration und erzeugt ein Repair-Issue** (Abschnitt 6). Kein automatisches Weiterhämmern gegen eine API, die Probleme meldet.
4. Zugangsdaten und Nachrichteninhalte nie loggen. Diagnostics redigieren (E-Mail, Passwort, Cookies, Tokens, ICS-URL, Namen, Nachrichteninhalte).
5. Mindestabstand zwischen zwei Abgleich-Abfragen: **120 s**, egal was konfiguriert ist.

---

## 1. Technischer Hintergrund (per Reverse Engineering ermittelt, Stand 27.11.2026)

- Frontend: Next.js (App Router). Auth: **better-auth** (Cookie-Session, ca. 60 Tage gültig, rollierend).
- Daten-API: **oRPC** unter `https://schule.schoolboost.de/api/rpc/<bereich>/<prozedur>`.
- Echtzeit: WebSocket `wss://ws.schoolboost.de/ws`.
- IDs sind UUIDs (Schule, Kind, Chat) bzw. teils cuid.

### 1.1 RPC-Aufruf

```
POST /api/rpc/<bereich>/<prozedur>
Content-Type: application/json
x-schoolboost-rpc-version: 19
Origin: https://schule.schoolboost.de
Cookie: <better-auth Session-Cookie>

{"json": { ...input... }}
```
- Prozeduren ohne Input: Body `{}`.
- Antwort: `{"json": <ergebnis>}`.
- Fehler: HTTP 4xx/5xx mit `{"json":{"defined":true,"code":"...","message":"...","data":{"upgradeRequired":bool,"serverProtocolVersion":"..","sessionMissing":bool,"zodError":...}}}`.
- **HTTP 412 + `code: PRECONDITION_FAILED` + `data.upgradeRequired: true`** ⇒ Protokollversion veraltet. `data.serverProtocolVersion` enthält die neue Nummer. Antwort-Header `x-schoolboost-rpc-version` ebenfalls.
- Batch-Endpunkt existiert (`/api/rpc/<pfad>/__batch__`), wird von uns **nicht** genutzt (Einzelaufrufe sind einfacher und robuster).

Die RPC-Protokollversion (`19`, seit 2026-12-27; vorher `16`, `15`) als Konstante `RPC_PROTOCOL_VERSION` in `const.py`. **Nicht** automatisch auf die vom Server gemeldete Version hochsetzen; stattdessen Repair (Abschnitt 6), denn eine neue Version kann geänderte Datenstrukturen bedeuten.

> **Ergänzt 2026-12-09 (nach dem Wechsel 15 → 16):** Feldvertrag + Prüflauf statt reinem Update-Warten.
> - `contract.py` listet je Prozedur jedes Antwortfeld, das ein Parser liest (Pfad + Art). Die Tabelle wird nicht von Hand gepflegt: `tests/test_contract.py` lässt alle Parser mit Zugriffsprotokoll über die Fixtures laufen und schlägt fehl, wenn Code und Tabelle auseinanderlaufen.
> - Jede Antwort wird lokal gegen den Vertrag geprüft (Feld vorhanden, Art, einige Plausibilitäten wie `dayOfWeek` 0–7, Uhrzeit-/Datumsformat). Verstoß ⇒ Pause + Repair `api_data_changed` mit den Feldnamen. Neue, ungenutzte Felder ⇒ nur Log-Zeile (INFO) + Diagnose, keine Pause.
> - Repair `rpc_protocol_outdated`: „OK“ startet einen **Prüflauf** mit der neuen Version (ein lesender Durchgang über alle genutzten Prozeduren, ~12 Anfragen, nichts wird übernommen). Besteht er, zeigt der Dialog das Ergebnis und übernimmt die Version erst nach erneuter Bestätigung (gespeichert im Store; eine neuere eingebaute Version hat Vorrang). Sonst bleibt die Integration pausiert und der Dialog nennt die Abweichungen.
> - Weiterhin nie automatisch: der Prüflauf startet nur auf Klick, die Übernahme nur nach bestandenem Prüflauf und zweitem Klick.

### 1.2 Authentifizierung (better-auth)

- Login: `POST https://schule.schoolboost.de/api/auth/sign-in/email` mit `{"email": "...", "password": "..."}` und Header `Origin: https://schule.schoolboost.de`. Session-Cookie aus der Antwort im aiohttp-CookieJar halten.
  - ⚠️ **Noch nicht live verifiziert.** Endpunkt ist im Client-Bundle referenziert (`/sign-in/email`, `/sign-in/username`). Beim Implementieren zuerst manuell testen; Cookie-Name hat ein konfigurierbares Präfix, daher **nicht** auf einen festen Cookie-Namen verlassen, sondern den CookieJar verwenden.
  - Falls 2FA aktiv ist (`twoFactorRedirect` o. Ä. in der Antwort): Config Flow bricht mit verständlicher Fehlermeldung ab (2FA wird in v1 nicht unterstützt).
- Session prüfen: `GET /api/auth/get-session` → `{user:{id, name, role, isStaff, ucsUser, twoFactorEnabled,...}, session:{expiresAt, activeSchoolId, activeRole, ...}}`.
  - `session.activeSchoolId` = `schoolId` für fast alle RPC-Aufrufe.
  - `user.role` muss `parent` sein, sonst Config Flow abbrechen (`not_a_parent`).
- Session-Cookie **persistieren** (in `config_entry.data` bzw. `Store`), damit nicht bei jedem HA-Start neu eingeloggt wird. Neuer Login nur, wenn die Session fehlt/abgelaufen ist.
- WebSocket-Token: `GET /api/auth/one-time-token/generate` → `{"token": "..."}` (verifiziert). Einmal-Token, für jede WS-Verbindung neu holen.

---

## 2. Projektstruktur

```
custom_components/schoolboost/
  __init__.py          # Setup, Runtime-Data, Pause-Logik, Services
  manifest.json        # iot_class: cloud_push (WS) – version, requirements: []
  const.py
  api.py               # SchoolboostClient (aiohttp, Auth, RPC, Fehler-Mapping)
  websocket.py         # SchoolboostRealtime (Stealth-WS, nur Trigger)
  scheduler.py         # Tagestyp-Ermittlung + Intervallberechnung
  coordinator.py       # MessagesCoordinator, DailyCoordinator
  config_flow.py       # User-Flow, Reauth, Options Flow
  repairs.py           # Repair-Flows (Resume)
  sensor.py
  binary_sensor.py
  calendar.py
  diagnostics.py
  services.yaml
  strings.json
  translations/de.json, en.json
hacs.json
README.md
tests/
```
Python ≥ 3.13, HA-Konventionen: `ConfigEntry.runtime_data`, `DataUpdateCoordinator`, `has_entity_name = True`, Übersetzungs-Keys für Entitätsnamen, `async_get_clientsession` **nicht** verwenden (eigene Session mit eigenem CookieJar via `async_create_clientsession(hass, cookie_jar=...)`).

---

## 3. Verwendete Endpunkte (alle lesend, alle verifiziert mit Eltern-Account)

| Zweck | Prozedur | Input | Ergebnis (relevant) |
|---|---|---|---|
| Kinder | `parents/getChildren` | `{schoolId}` | `[{id, authUserId, fullName, className, isOgs}]` |
| Stundenplan Kind | `parents/getChildTimetable` | `{schoolId, childId}` | `{childName, className, entries[{dayOfWeek, durationPeriods, period{periodNumber,name,startTime,endTime}, subjects[], teachers[], rooms[], customSlot}], breaks[], customSlots[], visibility{showsSubjects, showsRooms}}` |
| Chats/Kanäle | `chat/getMyChats` | `{schoolId, limit:50}` (+ `cursor`) | `{chats[{id, type, name, description, isPublic, unreadCount, lastMessageAt, messages[ letzte Nachricht ], ...}], nextCursor}` |
| Nachrichten | `message/getMessages` | `{schoolId, chatId, limit}` | `{messages[{id, chatId, createdAt, updatedAt, content(Klartext), sender{id, fullName, shortName}, hasAttachments, attachments[], isEdited, deletedAt, pollId, replyToId, systemKind}], nextCursor, hasMore}` |
| Ungelesen gesamt | `chat/getTotalUnreadMessages` | `{schoolId}` | `number` |
| Mitteilungen | `notifications/getFeed` | `{}` | `{items[{type, id, title, body(HTML), occurredAt, isRead, scope, actionUrl}]}` |
| Mitteilungen ungelesen | `notifications/getUnreadCounts` | – (Body `{}`) | `{count, ...}` |
| Krankmeldungen | `sickLeaves/list` | `{schoolId}` | `{data[], pageInfo{...}}` (Struktur von `data[]` noch unbekannt, war leer → defensiv parsen) |
| Termine | `calendar/getUserEvents` | `{schoolId}` | `{events[{id, title, description, link, start, end, allDay, category, customColor}]}` (optionale Datumsbereich-Parameter unbekannt) |
| Ferien/Feiertage | `holidays/listPublicBySchool` | `{schoolId}` | `{stateCode, holidays[{start, end, name, type: school_vacation|public_holiday, year}]}` |
| Bewegliche freie Tage der Schule | `holidays/listSchoolFreeDays` | `{schoolId}` (vermutet) | ⚠️ nicht verifiziert, defensiv behandeln, bei 4xx in v1 ignorieren **ohne** Pause (einziger Sonderfall, nur beim allerersten Aufruf zur Erkennung) |
| ICS-Feed | `calendarFeeds/getSettings` | `{schoolId}` | `{icsUrl, visibleCalendars, timezone}` |

Für Eltern **gesperrt** (403, nicht aufrufen): `parents/getParentChildren`.

`content` von Nachrichten ist Klartext mit `\n`. `notifications.body` ist HTML → für Sensoren zu Text strippen.

---

## 4. Aktualisierung & Zeitplan

### 4.1 Zwei Coordinators

- **MessagesCoordinator** (häufig): pro Abgleich **nur 2 Aufrufe**: `chat/getMyChats` (enthält `unreadCount` und `lastMessageAt` je Chat; Gesamtzahl ungelesen wird daraus summiert, `chat/getTotalUnreadMessages` entfällt) und `notifications/getUnreadCounts`. Folgeaufrufe nur bei Bedarf: `message/getMessages` nur für Chats mit neuerem `lastMessageAt`, `notifications/getFeed` nur wenn sich der Zähler geändert hat. `sickLeaves/list` stündlich an Schultagen 06–12 Uhr, sonst im DailyCoordinator.
  - Auslöser: (a) WebSocket-Trigger (debounced, 5 s), (b) Abgleich-Polling nach Zeitplan, (c) Service `schoolboost.refresh`.
  - Das Polling ist bei laufendem WS nur der **Abgleich**, falls ein Push verloren geht.
- **DailyCoordinator** (selten): `parents/getChildren`, `parents/getChildTimetable` je Kind, `calendar/getUserEvents`, `holidays/listPublicBySchool`, `holidays/listSchoolFreeDays`, `calendarFeeds/getSettings`.
  - Beim Start, täglich zur konfigurierbaren Uhrzeit (Standard 05:30) und per `schoolboost.refresh` mit `scope: all`.

Kein festes `update_interval` am MessagesCoordinator; stattdessen plant `scheduler.py` nach jedem Lauf den nächsten Zeitpunkt (`async_track_point_in_time`).

### 4.2 Tagestypen

Berechnet aus Wochentag + Ferien/Feiertagen (`holidays/listPublicBySchool`) + beweglichen freien Tagen (`listSchoolFreeDays`), Zeitzone `Europe/Berlin` (bzw. HA-Zeitzone):

- `school_day`: Mo–Fr, kein Feiertag, keine Ferien, kein schulfreier Tag.
- `eve_of_school_day`: Tag ist **kein** Schultag, aber der **nächste** Tag ist ein Schultag (deckt Sonntagabend und letzten Ferientag ab; entfällt automatisch, wenn Montag Feiertag ist).
- `free_day`: alle übrigen Tage.

### 4.3 Zeitfenster (Options Flow, Standardwerte)

Jeder Tagestyp hat eine Liste von Fenstern `start–ende: intervall`. Lücken fallen auf das „sonst“-Intervall des Tagestyps.

| Tagestyp | Fenster (Standard) | sonst |
|---|---|---|
| `school_day` | 06:00–08:00: 5 min · 08:00–16:00: 10 min · 16:00–21:00: 15 min | 60 min |
| `eve_of_school_day` | 08:00–17:00: 60 min · 17:00–22:00: 15 min | 180 min |
| `free_day` | 08:00–21:00: 60 min | 180 min |

> **Geändert 2026-11-28 (nach dem Live-Test):** Standard jetzt höchstens stündlich, nur vor der Schule 2×/h – `school_day` 06:00–08:00: 30 · 08:00–16:00: 60 · 16:00–21:00: 90 (sonst 60); `eve_of_school_day` 08:00–17:00: 60 · 17:00–22:00: 60 (sonst 180); `free_day` unverändert; WS-Schwellwert 30 statt 15 (WS nur morgens vor der Schule).

- Untergrenze 2 min (Validierung im Options Flow + Clamp im Code).
- Eingabe im Options Flow pragmatisch als Textfeld je Tagestyp, z. B. `06:00-08:00=5, 08:00-16:00=10, 16:00-21:00=15`, plus Zahlenfeld „sonst“. Parser mit sauberer Fehlermeldung.
- Weitere Optionen: Uhrzeit DailyCoordinator (Standard 05:30), WebSocket an/aus (Standard an), „WebSocket nur in Fenstern mit Intervall ≤ X min“ (Standard 15 → nachts/an freien Tagen tagsüber kein WS).
- Nach Ändern der Optionen: Neuplanung ohne Neustart.

### 4.4 Neue Nachrichten erkennen

- Pro Chat `last_seen_message_id` + `last_seen_created_at` im `homeassistant.helpers.storage.Store` persistieren (überlebt Neustarts).
- Erster Lauf nach Einrichtung: nur Stand merken, **keine** Events feuern.
- Bei jedem Abgleich: Wenn `lastMessageAt` eines Chats neuer ist als gespeichert → `message/getMessages` (limit 20, weiter blättern bis gespeicherte ID erreicht, max. 3 Seiten) → für jede neue Nachricht (chronologisch) Event feuern. `deletedAt != null` und `systemKind != null` überspringen.
- Analog für `notifications/getFeed`: neue `id`s → Event.

---

## 5. WebSocket (Stealth-Modus, nur Trigger)

Ziel: Benachrichtigung über neue Daten **ohne** Presence-Signale. Die Integration darf für Lehrkräfte/andere Eltern **nicht** als online, aktiv, tippend oder „schaut gerade in den Chat“ sichtbar werden.

### 5.1 Verbindung

1. Token holen: `GET /api/auth/one-time-token/generate`.
2. `wss://ws.schoolboost.de/ws` öffnen (Header `Origin: https://schule.schoolboost.de`).
3. Sofort senden:
   ```json
   {"type":"AUTH_REQUEST","data":{"token":"<ott>","protocolVersion":"<WS_PROTOCOL_VERSION>","capabilities":["SCHOOL_DATA_CHANGED"]}}
   ```
   - Verifiziert: mit `protocolVersion: "1"` und nur `SCHOOL_DATA_CHANGED` kommt `AUTH_SUCCESS` (`data.rejoinedRoomIds: []`, `data.acceptsViewingRoom: true`).
   - ⚠️ Die vom Web-Client tatsächlich gesendete `protocolVersion` ist nicht sicher ermittelt. Beim Implementieren im Browser verifizieren (z. B. `WebSocket.prototype.send` patchen und Seite neu laden) und als `WS_PROTOCOL_VERSION` festlegen.
   - **Capabilities bewusst minimal.** Der Web-Client meldet zusätzlich `DIRECT_PEER_PRESENCE`, `APP_PRESENCE`, `TRANSPORT_RESYNC`, `VIEWING_ROOM`. Diese **nie** melden.

### 5.2 Verbotene Nachrichten (niemals senden)

`JOIN_ROOM`, `LEAVE_ROOM`, `VIEWING_ROOM`, `PRESENCE_ACTIVE`, `PRESENCE_AWAY`, `TYPING_START`, `TYPING_STOP`, `VOICE_RECORDING_START`, `VOICE_RECORDING_STOP`, alles mit Message-/Read-Bezug.

Erlaubt zu senden: nur `AUTH_REQUEST` und `PONG` (als Antwort auf Server-`PING`, falls der Server das verlangt; Format beim Implementieren prüfen). Keine eigenen PINGs, Keepalive über aiohttp-Heartbeat auf Protokollebene.

Code-Absicherung: zentrale `_send()`-Methode mit **Allowlist** (`{"AUTH_REQUEST", "PONG"}`), alles andere wirft eine Exception. Unit-Test dafür.

### 5.3 Empfangene Nachrichten

Nachrichtenformat: `{"id","type","timestamp","data"}`. Folgende Typen lösen einen (debounced) Abgleich des MessagesCoordinators aus:
`MESSAGE_RECEIVE`, `MESSAGE_EDITED`, `MESSAGE_DELETED`, `UNREAD_COUNT_UPDATE`, `CHAT_CREATED`, `CHAT_UPDATED`, `CHAT_REFRESH`, `CHAT_SYNC_REQUIRED`, `MESSAGE_SYNC_REQUIRED`, `NOTIFICATION_NEW`, `NOTIFICATIONS_REFRESH`, `NOTIFICATIONS_UNREAD_COUNT`, `SCHOOL_DATA_CHANGED`.
Alle anderen ignorieren (Debug-Log nur mit Typ, nie mit Inhalt).

- WS-Daten werden **nicht** direkt in Entitäten geschrieben. Quelle der Wahrheit ist immer der RPC-Abgleich.
- Offen: ob `MESSAGE_RECEIVE` ohne `JOIN_ROOM` ankommt. Falls nicht, reichen voraussichtlich `UNREAD_COUNT_UPDATE`/`CHAT_UPDATED`. Wenn gar nichts ankommt, bleibt das Polling nach Zeitplan; das ist akzeptabel. **Auf keinen Fall** Räume betreten, um Events zu bekommen.

### 5.4 Fehler & Reconnect

- `AUTH_ERROR`, `INVALID_TOKEN`, `TOKEN_EXPIRED`, `UNAUTHORIZED` → einmal neues OTT holen und neu verbinden; schlägt das fehl → Pause + Repair (Abschnitt 6).
- Close-Code `4004` (`PROTOCOL_UPGRADE_REQUIRED`) → Pause + Repair `ws_protocol_outdated`.
- `RATE_LIMIT_EXCEEDED`, `INTERNAL_ERROR` → Pause + Repair.
- Unerwarteter Verbindungsabbruch ohne Fehlercode (Netzwerk): Reconnect mit exponentiellem Backoff (30 s → max. 30 min), Polling läuft weiter.
- WS nur verbinden, solange die Integration nicht pausiert ist und das aktuelle Zeitfenster WS erlaubt (Option 4.3).

---

## 6. Fehlerbehandlung: Repair + Pause

**Grundsatz:** Sobald die schoolboost-API mit einem HTTP-Fehler antwortet (Status ≥ 400) oder der WebSocket einen der Fehler aus 5.4 meldet, wird die Integration **pausiert** und ein **Repair-Issue** erstellt.

### 6.1 Pause

- Pause-Zustand in `runtime_data` + persistiert im `Store` (überlebt Neustart: nach HA-Neustart bleibt pausiert, bis der Nutzer das Repair löst).
- Pausiert bedeutet: keine geplanten Abfragen, WS getrennt, `schoolboost.refresh` wird mit `HomeAssistantError` („Integration pausiert, siehe Reparaturen“) abgelehnt.
- Entitäten behalten ihren letzten Wert; Binary Sensor `api_paused` = an; Diagnose-Sensor `status` = `paused` mit Attribut `reason`, `http_status`, `procedure`, `since`.

### 6.2 Repair-Issues (`ir.async_create_issue`, `is_fixable=True`, Severity `ERROR`)

| issue_id | Auslöser | Text (sinngemäß) | Fix-Flow |
|---|---|---|---|
| `rpc_protocol_outdated` | HTTP 412 mit `upgradeRequired` | „schoolboost hat die API-Version von {old} auf {new} geändert.“ | Bestätigen = Prüflauf mit {new} (siehe 1.1, Ergänzung 2026-12-09); bestanden → zweite Bestätigung übernimmt, sonst bleibt pausiert |
| `ws_protocol_outdated` | WS Close 4004 | analog | analog |
| `auth_failed` | HTTP 401, 403 mit `sessionMissing`, Login fehlgeschlagen | „Anmeldung bei schoolboost fehlgeschlagen.“ | Startet den **Reauth-Flow** (`entry.async_start_reauth`) |
| `rate_limited` | HTTP 429, WS `RATE_LIMIT_EXCEEDED` | „schoolboost begrenzt die Anfragen. Intervalle prüfen.“ | Erneut versuchen |
| `session_revoked` | WS `SESSION_EVICTED` / `SESSION_REVOKED` | siehe 6a | Startet Reauth-Flow |
| `request_budget_exceeded` | Request-Deckel aus 6a erreicht | „Die Integration hat ihr Anfragebudget erreicht und pausiert zum Schutz des Accounts.“ | Erneut versuchen (frühestens nach Ablauf des Stunden-Fensters) |
| `api_data_changed` | Antwort verletzt den Feldvertrag (`contract.py`) | „schoolboost hat auf {procedure} mit Daten geantwortet, die die Integration nicht sicher lesen kann: {fields}“ | Erneut versuchen |
| `api_error` | alle übrigen ≥ 400 (inkl. 400 Validierungsfehler, 403, 404, 5xx) | „schoolboost hat mit HTTP {status} auf {procedure} geantwortet: {message}“ | Erneut versuchen |

- 400 mit `zodError` ⇒ deutet auf geänderte API-Struktur hin; im Repair-Text erwähnen.
- **Ausnahme (2026-11-30):** HTTP 403 auf `parents/getChildTimetable` pausiert nicht – der Stundenplan gilt als von der Schule nicht freigegeben (Sensoren leer, Hinweis auf der Karte, täglich erneut gefragt). Jeder andere Fehler, auch ein 500 auf derselben Prozedur, pausiert weiter.
- Fix-Flow „Erneut versuchen“: ein einzelner Testaufruf (`auth/get-session` + `chat/getTotalUnreadMessages`). Erfolgreich → Issue löschen, Pause aufheben, Coordinators + WS neu starten. Fehlgeschlagen → Issue mit aktuellem Grund aktualisieren, bleibt pausiert. Hat sich der Grund dabei geändert (Issue ersetzt), führt der offene Dialog bei einer neuen API-Version direkt zum Prüflauf (eigener Klick), sonst verweist er auf den neuen Eintrag.
- Zusätzlich lösen ein **Neuladen** der Integration oder ein erfolgreicher Reauth die Pause auf.
- Nur **ein** aktives Issue zur Zeit (das neueste ersetzt ältere).

### 6.3 Keine HTTP-Antwort (Timeout, DNS, Verbindungsfehler)

Das ist kein „API meldet ein Problem“, sondern Netzwerk. Verhalten: Backoff (Intervall ×2, max. 60 min). Nach **3 aufeinanderfolgenden** Fehlschlägen → Pause + Repair `api_unreachable` (Fix: erneut versuchen). Timeout pro Request: 20 s.

### 6.4 Was nie passieren darf

- Automatische Wiederholung nach HTTP-Fehler.
- Automatisches Hochsetzen der Protokollversion (nur nach Prüflauf + Bestätigung im Repair, siehe 1.1).
- Neuer Login-Versuch in Schleife (better-auth hat Rate-Limits; nach einem fehlgeschlagenen Login sofort Pause).

---

## 6a. Schutz vor Sperrung des Accounts

Der Account ist der echte Eltern-Zugang zur Schulkommunikation. Eine Sperrung wäre deutlich schlimmer als eine fehlende HA-Entität. Daher gilt: lieber weniger Daten als ein auffälliges Zugriffsmuster.

**Login und Sessions**
- Login nur im Config Flow, im Reauth-Flow und wenn eine gespeicherte Session nachweislich ungültig ist. **Maximal 1 Login-Versuch pro 6 Stunden**, technisch erzwungen (Zeitstempel im `Store`). Ein fehlgeschlagener Login → sofort Pause + Repair `auth_failed`, nie automatisch wiederholen.
- Session-Cookie persistieren und wiederverwenden; Session-Ablauf (`expiresAt`) beobachten. better-auth verlängert rollierend, also nicht proaktiv neu einloggen.
- WS-Close-Codes `SESSION_EVICTED` und `SESSION_REVOKED` (im Client-Bundle vorhanden; deutet auf eine Begrenzung gleichzeitiger Sessions hin) → Pause + Repair `session_revoked` mit Hinweis „Möglicherweise wurde die Sitzung durch eine Anmeldung auf einem anderen Gerät beendet“. **Kein** automatischer Neu-Login, sonst kicken sich Integration und Handy-App gegenseitig raus.
- One-Time-Token nur direkt vor einem WS-Verbindungsaufbau holen, nie auf Vorrat.

**Anfragevolumen**
- Alle Anfragen strikt **sequenziell** (ein `asyncio.Lock` im Client), mindestens 500 ms Abstand zwischen zwei Requests. Keine parallelen Aufrufe, kein Batch.
- **Jitter** auf jedes geplante Intervall: ±15 % zufällig, damit kein exaktes Minutenraster entsteht. Täglicher Abruf ebenfalls mit ±10 min Jitter.
- **Harter Request-Deckel** als Sicherung gegen Bugs: max. 40 Requests pro Stunde und 400 pro Tag (Konstanten in `const.py`). Wird ein Deckel erreicht → Pause + Repair `request_budget_exceeded`. Zähler im `Store`, überlebt Neustarts.
- `Retry-After`-Header bei 429/503 im Repair-Text anzeigen; „Erneut versuchen“ im Repair-Flow ist vorher gesperrt.
- Zielwert an einem Schultag mit Standard-Zeitplan: unter 250 Requests. Im Diagnose-Sensor `requests_today` sichtbar machen.

**WebSocket**
- Höchstens **eine** WS-Verbindung pro Config Entry.
- Reconnects begrenzen: max. 6 pro Stunde. Danach WS für den Rest der Stunde aus, Polling läuft weiter.
- Nach Pause, Reload oder Optionsänderung alte Verbindung sauber schließen, bevor eine neue aufgebaut wird.

**Unauffällig und ehrlich**
- Ehrlicher User-Agent: `ha-schoolboost/<version> (Home Assistant)`. Keinen Browser vortäuschen.
- Nur JSON-Endpunkte aus Abschnitt 3. Keine RSC-/Seitenabrufe (`?_rsc=`), kein Download von Anhängen, keine Telemetrie (`otlp.schoolboost.de`).
- Nicht anfassen: `appAttestation/*` (Geräte-Attestierung der nativen Apps).

**Entwicklung und Tests**
- Tests ausschließlich gegen Fixtures, nie gegen die Live-API.
- Für manuelle Live-Tests ein Dev-Modus (`options.debug_slow_mode`), der alle Intervalle auf mindestens 30 min setzt.
- Während der Entwicklung nicht mehrere HA-Instanzen gleichzeitig mit demselben Account laufen lassen.

---

## 7. Config Flow

- **User-Step:** E-Mail, Passwort. Ablauf: Login → `get-session` → Rolle prüfen → `schoolId` aus `activeSchoolId` → `parents/getChildren` als Test. `unique_id` = `user.id`. Titel = „schoolboost ({user.name})“.
- Fehler-Keys: `invalid_auth`, `two_factor_unsupported`, `not_a_parent`, `cannot_connect`, `protocol_outdated`, `unknown`.
- **Reauth-Flow:** Passwort neu eingeben (E-Mail vorbelegt).
- **Options Flow:** Zeitfenster je Tagestyp (4.3), Uhrzeit Tagesabruf, WebSocket an/aus, WS-Schwellwert, max. Länge Nachrichtentext im Sensorzustand (Standard 255, HA-Limit).
- Mehrere Schulen pro Account: v1 nimmt `activeSchoolId`. (Der Endpunkt `userContexts/list` braucht `accountId`; Mehrschul-Support später.)

---

## 8. Entitäten

### Gerät „schoolboost Konto“
| Entität | Typ | Zustand / Attribute |
|---|---|---|
| `unread_messages` | sensor | Summe ungelesener Chat-Nachrichten |
| `unread_notifications` | sensor | ungelesene Mitteilungen |
| `last_message` | sensor | Text der neuesten Nachricht über alle Kanäle (gekürzt); Attr.: `chat_name`, `sender`, `created_at`, `full_text`, `has_attachments`, `chat_id`, `message_id` |
| `last_notification` | sensor | Titel; Attr.: `text` (HTML entfernt), `occurred_at` |
| `new_messages` | binary_sensor | an, solange `unread_messages > 0` |
| `sick_leaves_open` | sensor | Anzahl Krankmeldungen; Attr. `items`: je Eintrag nur `child_id`, `start`, `end` (lokale Tage) – keine Rohdaten, solange die Struktur unbekannt ist (Review-Hinweis hacs/default#16079) |
| `next_holiday` | sensor (timestamp) | Beginn der nächsten Ferien; Attr.: `name`, `end` |
| `day_type` | sensor (enum, Diagnose) | `school_day` / `eve_of_school_day` / `free_day` |
| `next_update` | sensor (timestamp, Diagnose) | nächster geplanter Abgleich |
| `poll_interval` | sensor (Diagnose, min) | aktuell gültiges Intervall |
| `requests_today` | sensor (Diagnose) | Anzahl API-Requests heute; Attr.: `requests_last_hour`, Deckel |
| `websocket` | binary_sensor (connectivity, Diagnose) | WS verbunden |
| `api_paused` | binary_sensor (problem, Diagnose) | Pause aktiv; Attr.: Grund |
| `calendar` | calendar | Termine aus `calendar/getUserEvents` + Ferien/Feiertage |

### Gerät je Kanal (Chat, `type == CHANNEL` oder Direktchat)
| Entität | Typ | Zustand / Attribute |
|---|---|---|
| `last_message` | sensor | gekürzter Text; Attr.: `full_text`, `sender`, `created_at`, `has_attachments`, `attachment_count` |
| `unread` | sensor | `unreadCount` |

Neue Kanäle zur Laufzeit dynamisch hinzufügen; verschwundene Kanäle → Entitäten `unavailable` (nicht automatisch löschen).

### Gerät je Kind
| Entität | Typ | Zustand / Attribute |
|---|---|---|
| `class` | sensor | Klassenname; Attr.: `ogs` |
| `lessons_today` | sensor | Anzahl Stunden heute; Attr.: Liste `{period, start, end, subject, teacher, room}` |
| `school_start_today` / `school_end_today` | sensor (timestamp) | erste/letzte Stunde heute (`None` an freien Tagen) |
| `next_lesson` | sensor | Fach der nächsten Stunde; Attr.: `start`, `end`, `teacher`, `room` |
| `lessons_tomorrow` | sensor | wie heute, für den nächsten Schultag; Attr.: `date` |

`dayOfWeek`-Konvention (0=So oder 1=Mo?) beim Implementieren anhand echter Daten prüfen.

Kindernamen nur als Gerätename (vom Nutzer umbenennbar), nicht in `entity_id` erzwingen.

---

## 9. Events

- `schoolboost_new_message`: `{entry_id, chat_id, chat_name, chat_type, message_id, sender, text, created_at, has_attachments, attachment_count}`
- `schoolboost_new_notification`: `{entry_id, notification_id, title, text, occurred_at}`
- `schoolboost_paused` / `schoolboost_resumed`: `{entry_id, reason}` → damit kann der Nutzer sich bei Pause zusätzlich benachrichtigen.

Zusätzlich `event`-Entität (`EventEntity`) „Neue Nachricht“ am Konto-Gerät, damit Automationen im UI ohne YAML-Event-Trigger möglich sind.

---

## 10. Services

- `schoolboost.refresh` – Felder: `config_entry_id` (optional), `scope: messages|all` (Standard `messages`). Respektiert Mindestabstand 120 s (sonst `HomeAssistantError`). Abgelehnt im Pause-Zustand.

Keine schreibenden Services.

---

## 11. Diagnostics

`async_get_config_entry_diagnostics`: Optionen, Pause-Status, letzter Fehler (Status, Prozedur, Code), Anzahl Chats/Kinder, Tagestyp, nächster Abruf, WS-Status, letzte 20 empfangene WS-Typen (nur `type` + Zeit). Alles Personenbezogene redigiert (`async_redact_data`).

---

## 12. Tests (pytest-homeassistant-custom-component)

- Config Flow: Erfolg, falsches Passwort, 2FA, kein Elternteil, 412.
- Scheduler: Tagestypen inkl. Sonntag, letzter Ferientag, Montag-Feiertag, Zeitfenster-Grenzen, Untergrenze 120 s, Parser-Fehler.
- Neue-Nachrichten-Erkennung: erster Lauf ohne Events, Paging, gelöschte/System-Nachrichten.
- Fehlerbehandlung: jeder Statuscode → richtiges Issue + Pause; Resume-Flow; Pause überlebt Neustart; 3× Timeout → Pause.
- WS: Allowlist (`JOIN_ROOM` etc. wirft), Capabilities exakt `["SCHOOL_DATA_CHANGED"]`, 4004 → Repair, Trigger-Debounce.
- Sperrschutz: max. 1 Login pro 6 h, Request-Deckel greift, Requests laufen sequenziell, Jitter liegt im Rahmen, Reconnect-Limit, `SESSION_EVICTED` führt nicht zu Neu-Login.
- Sicherstellen, dass keine Mutation-Prozedur im Code vorkommt (Test, der `api.py` nach `mark`/`create`/`update`/`delete` in Prozedurnamen durchsucht).

Fixtures: anonymisierte JSON-Beispielantworten unter `tests/fixtures/` (keine echten Namen/Inhalte).

---

## 13. Vorgehen / Reihenfolge

1. `api.py` + Login manuell gegen echte API verifizieren (Punkte mit ⚠️).
2. Config Flow + MessagesCoordinator + Konto-/Kanal-Sensoren + Events.
3. Pause/Repair-Logik vollständig (vor WS!).
4. Scheduler + Options Flow.
5. WebSocket (Stealth) + WS-Protokollversion verifizieren.
6. DailyCoordinator: Kinder, Stundenplan, Kalender, Ferien.
7. Diagnostics, Tests, README (Hinweis: inoffiziell, keine Verbindung zur schoolboost GmbH, nur lesend).

## 14. Offene Punkte

- Login-Endpunkt `sign-in/email` live testen.
- `WS_PROTOCOL_VERSION` des Web-Clients ermitteln.
- Ob WS-Events ohne `JOIN_ROOM` kommen (mit echter neuer Nachricht testen).
- Struktur von `sickLeaves/list` → `data[]`.
- Input von `holidays/listSchoolFreeDays` und Datumsbereich-Parameter von `calendar/getUserEvents`.
- `dayOfWeek`-Konvention im Stundenplan.
- Ob Server-`PING` ein `PONG` erwartet.
- Ob schoolboost die Zahl gleichzeitiger Sessions begrenzt (Login der Integration darf die Handy-App nicht abmelden). Vor dem ersten Live-Login prüfen: in der App angemeldet bleiben, Integration einloggen, danach App weiter nutzbar?
- Nutzungsbedingungen von schoolboost auf Regeln zu automatisiertem Zugriff prüfen.
