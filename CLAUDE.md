# CLAUDE.md – ha-schoolboost

Inoffizielle, **rein lesende** HA-Integration für schoolboost (Eltern). Domain `schoolboost`.
Repo `olli-dot-dev/ha-schoolboost` (privat). Vollständige Spezifikation: `docs/SPEC.md` –
**Abschnitt 0 und 6a sind nicht verhandelbar** (nur lesen, nie online erscheinen, jeder
HTTP-Fehler pausiert, Login max. 1×/6 h, Request-Deckel).

## Aufbau
- `api.py` – Client, `READ_PROCEDURES`-Allowlist (`rpc()` verweigert alles andere), Budget, Lock + 0,5 s Abstand.
- `manager.py` – Orchestrierung: Session/Auto-Login (6-h-Sperre), Sync-Zyklus, Zeitplan-Timer, Pause/Repair, WS-Lebenszyklus.
- `coordinator.py` – Coordinators ohne `update_interval`; der Manager ruft `async_fetch()` und `async_set_updated_data()` (Fehler erreichen den Coordinator nie → Entitäten behalten Werte).
- `scheduler.py` – Tagestypen, Zeitfenster-Parser, `plan()` mit Jitter und 120-s-Untergrenze.
- `websocket.py` – Stealth-WS, `_send()`-Allowlist `{AUTH_REQUEST, PONG}`.
- `frontend.py` + `frontend/schoolboost-child-card.js` – Kind-Karte (nur lesend), Static-Path + Lovelace-Ressource; Schalter heißen `hide_*` (Editor zeigt fehlende Keys als „aus“).
- `contract.py` – Feldvertrag (welche Antwortfelder Parser lesen) + `check()`; Tabelle wird von `tests/test_contract.py` erzeugt/geprüft (Tracking-Proxies über die Fixtures) – nach Parser-Änderungen den Test laufen lassen und die ausgegebene Tabelle einfügen. Verstoß zur Laufzeit ⇒ Pause `api_data_changed`.
- `probe.py` – Prüflauf einer neuen API-Version aus dem Repair `rpc_protocol_outdated` (nichts wird übernommen); `effective_rpc_version()` (übernommene Version im Store, neuere eingebaute gewinnt).
- `storage.py` – persistenter Zustand (Cookies, Pause, Marker, Budget, letzter Login, Tagesdaten-Cache ohne ICS-URL; Start nutzt ihn, wenn er nach dem letzten Tages-Slot geholt wurde).
- Nie `ConfigEntryNotReady` werfen (HA-Retries = Hämmern) – stattdessen pausieren.
- Reload hebt Pause auf (`CoreState.running`), Neustart nicht.

## Entwicklung
- `uv run pytest` (nur Fixtures, nie Live-API), `uv run ruff check . && uv run ruff format --check . && uv run mypy`.
- Live-Verifikation nur mit `dev/live_check.py` (Credentials via Env, gibt nur Strukturen aus). Nie mehrere Instanzen mit demselben Account.
- `custom_components/schoolboost/strings.json` + Übersetzungen werden mit identischen Keys gepflegt (`tests/test_translations.py`).

## Live bestätigt (2026-11-27, Test auf Prod .15)
- Login `sign-in/email` + get-session ok; Handy-App bleibt parallel angemeldet.
- `WS_PROTOCOL_VERSION = "1"` → `AUTH_SUCCESS`. In ~11 min kein App-PING gesehen.
- `listSchoolFreeDays` braucht `from`/`to` (ISO-Datum) → 200, 16 Einträge.
- Stundenplan-Fächer: `name`/`shortName`/`code` (App zeigt `shortName`, z. B. „X“ = Unterricht findet statt, `name` „UU“).
- HA-Clientsession nie `close()`n: Config-Flow `auto_cleanup=False` + `detach()`, Entry-Session räumt HA ab.

## Annahmen, die live noch zu prüfen sind (Spec §14)
- `sign-in/email`-Body/Antwort (2FA-Erkennung über `twoFactorRedirect`).
- `WS_PROTOCOL_VERSION = "1"`; PING/PONG-Format (wir antworten `{"type":"PONG"}`); WS-Fehler kommen als Typ, `ERROR.data.code` oder Close-Reason – alle drei werden ausgewertet.
- Cursor-Feldname beim Blättern: `cursor` (getMyChats/getMessages).
- `dayOfWeek`: Heuristik in `models._weekday_offset` (Mo=1, außer 0 kommt vor und 5 nicht).
- Ferien-`end` inklusiv; `listSchoolFreeDays` defensiv (4xx beim ersten Aufruf → dauerhaft aus, ohne Pause).
- `sickLeaves/list` → `data[]` roh durchgereicht.
