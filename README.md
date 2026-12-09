# schoolboost für Home Assistant (inoffiziell)

> **Inoffiziell.** Diese Integration steht in keiner Verbindung zur schoolboost GmbH.
> Sie ist **rein lesend**: Sie markiert nichts als gelesen, sendet nichts und erscheint
> in schoolboost nicht als „online“.

Bringt die Eltern-Sicht von [schoolboost](https://schule.schoolboost.de) nach Home Assistant –
vor allem **neue Kanal-/Chat-Nachrichten** (Elternbriefe), dazu Mitteilungen, Stundenplan,
Krankmeldungen, Termine und Ferien.

## Installation

Noch nicht im Standard-Store von HACS – vorerst als benutzerdefiniertes Repository installieren.

### Mit einem Klick (empfohlen)

[![Home Assistant öffnen und das Repository im Home Assistant Community Store anzeigen.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=olli-dot-dev&repository=ha-schoolboost&category=integration)

Ein Klick auf den Button fügt das Repository direkt in HACS hinzu und öffnet die Integration.
Dann auf **Herunterladen** klicken und Home Assistant neu starten.

### Über HACS (benutzerdefiniertes Repository, von Hand)

1. HACS in der Seitenleiste von Home Assistant öffnen
2. **⋮ → Benutzerdefinierte Repositories** wählen
3. `https://github.com/olli-dot-dev/ha-schoolboost` mit der Kategorie **Integration** hinzufügen
4. **schoolboost (inoffiziell)** in der HACS-Liste suchen und auf **Herunterladen** klicken
5. Home Assistant neu starten

### Manuell

1. Den Ordner `custom_components/schoolboost` in das Verzeichnis `config/custom_components/`
   von Home Assistant kopieren
2. Home Assistant neu starten

### Einrichtung

*Einstellungen → Geräte & Dienste → Integration hinzufügen → schoolboost*. Anmeldung mit
E-Mail und Passwort des **Eltern-Kontos**. Zwei-Faktor-Anmeldung wird in v1 nicht unterstützt.

## Was du bekommst

**Gerät „schoolboost Konto“:** ungelesene Nachrichten/Mitteilungen, letzte Nachricht,
letzte Mitteilung, „Neue Nachrichten“ (Binärsensor), Krankmeldungen, nächste Ferien,
Kalender (Termine + Ferien/Feiertage), Event-Entität „Neue Nachricht“, dazu Diagnose
(Tagestyp, nächster Abgleich, Intervall, Anfragen heute, Echtzeit-Verbindung, Pausiert, Status).

**Ein Gerät je Kanal/Chat:** letzte Nachricht, ungelesen.

**Ein Gerät je Kind:** Klasse, Stunden heute, Schulbeginn/-ende heute, nächste Stunde,
Stunden am nächsten Schultag.

### Events

| Event | Daten |
|---|---|
| `schoolboost_new_message` | `entry_id, chat_id, chat_name, chat_type, message_id, sender, text, created_at, has_attachments, attachment_count` |
| `schoolboost_new_notification` | `entry_id, notification_id, title, text, occurred_at` |
| `schoolboost_paused` / `schoolboost_resumed` | `entry_id, reason` |

Beim ersten Abgleich nach der Einrichtung werden keine Events gefeuert (nur Stand gemerkt).

```yaml
automation:
  - alias: Elternbrief aufs Handy
    triggers:
      - trigger: event
        event_type: schoolboost_new_message
    actions:
      - action: notify.mobile_app_handy
        data:
          title: "{{ trigger.event.data.chat_name }}"
          message: "{{ trigger.event.data.text[:200] }}"
```

### Aktion `schoolboost.refresh`

Sofortiger Abgleich (`scope: messages` oder `all`). Frühestens 120 s nach dem letzten Abgleich,
nicht im Pause-Zustand.

### Dashboard-Karte „schoolboost – Kind“

Wird mit der Integration ausgeliefert und automatisch als Lovelace-Ressource registriert.
Dashboard bearbeiten → Karte hinzufügen → „schoolboost – Kind“ → Kind wählen. Zeigt Klasse/OGS,
den heutigen Stundenplan (laufende Stunde hervorgehoben, nach Schulschluss bzw. an freien Tagen
die nächste Stunde), Krankmeldungen des Kindes, die nächsten Termine und die nächsten Ferien.
Die Karte liest nur vorhandene Entitäten und den Kalender – sie fragt schoolboost nicht selbst ab.

```yaml
type: custom:schoolboost-child-card
device: <Geräte-ID des Kindes>   # im Editor auswählbar
subject_display: name            # name | short | both
max_events: 3
days: 14
hide_sick: false
hide_events: false
hide_holidays: false
```

## Zeitplan

Abgefragt wird je nach Tagestyp (Schultag / Vorabend eines Schultags / freier Tag) in
konfigurierbaren Zeitfenstern, standardmäßig an Schultagen 06–08 Uhr alle 30 min, 08–16 Uhr
stündlich, 16–21 Uhr alle 90 min, sonst stündlich. Jedes Intervall bekommt ±15 % Zufall. Zusätzlich
lauscht eine Echtzeit-Verbindung (nur in Fenstern mit kurzem Intervall) auf „es gibt Neues“ –
der eigentliche Abruf läuft immer über die normale Abfrage.

## Schutz des Kontos

Der Account ist der echte Eltern-Zugang. Deshalb:

- **Pause statt Weiterhämmern:** Jede HTTP-Fehlerantwort pausiert die Integration und legt eine
  Reparatur an (*Einstellungen → System → Reparaturen*). Dort „erneut versuchen“ oder neu anmelden.
  Neuladen der Integration hebt die Pause ebenfalls auf; ein HA-Neustart nicht.
- **API-Änderungen:** Jede Antwort wird gegen die Liste der genutzten Felder geprüft; fehlt
  ein Feld oder ändert es seine Art, pausiert die Integration mit den Feldnamen in der Reparatur.
  Neue, ungenutzte Felder stehen nur in Log und Diagnose. Meldet schoolboost eine neue
  API-Version, prüft „Absenden“ in der Reparatur diese Version mit einem lesenden Testabgleich
  (~12 Anfragen) und übernimmt sie erst nach einer zweiten Bestätigung.
- Höchstens 1 automatischer Login-Versuch pro 6 Stunden, nie in Schleife.
- Alle Anfragen nacheinander, mind. 0,5 s Abstand, harter Deckel 40/Stunde und 400/Tag.
- Ehrlicher User-Agent, keine Anhänge, keine Telemetrie.

## Datenschutz

Zugangsdaten und Nachrichteninhalte werden nicht geloggt; die Diagnosedaten enthalten nur
Zähler und Status. Nachrichtentexte landen – wie bei jeder Integration – in Zuständen/Attributen
und damit im Recorder von Home Assistant.

## Entwicklung

```bash
uv sync
uv run pytest
uv run ruff check . && uv run mypy
```

Tests laufen ausschließlich gegen Fixtures. Für manuelle Live-Tests: Option „Dev-Modus“
(alle Intervalle ≥ 30 min) und `dev/live_check.py` (gibt nur Strukturen aus, keine Inhalte).
