# Guild Activity Bot

![Tests](https://github.com/Yuhai-D-dev/guild-activity-bot/actions/workflows/tests.yml/badge.svg)

Discord-Bot zur **Anwesenheitserfassung und Verwaltung einer Gaming-Community** (ca. 350 Mitglieder).
Der Bot erkennt Gruppen-Events in den Discord-Kanälen, vergibt Aktivitätspunkte, prüft eine monatliche
Mindestaktivität, erstellt Excel-Berichte und schließt jeden Monat automatisch ab.

> **Kontext:** Kundenprojekt, das ich gewartet und nach Anforderungen des Auftraggebers weiterentwickelt habe.
> Veröffentlichung mit Zustimmung des Auftraggebers. Für diese öffentliche Version wurden alle echten
> Server-IDs und Nutzerdaten entfernt; die Konfiguration liegt in einer separaten Datei.
> Die Benutzeroberfläche des Bots ist Russisch (Sprache der Community); Code und Kommentare sind Englisch.

## Funktionen

- **Automatische Anwesenheitserfassung** – ein Beitrag, der genug Spieler markiert, zählt als Event.
  Alle markierten Spieler erhalten Punkte, der Autor wird als Leiter gezählt. Scans laufen täglich
  um 02:00 und 06:00 Uhr oder per Knopfdruck.
- **Monatliche Norm** – jeder Spieler hat ein Punkteziel; wer mitten im Monat beitritt, bekommt ein
  anteiliges Ziel. Rollen ohne Norm werden berücksichtigt.
- **Automatischer Monatsabschluss** – letzter Scan → geprüftes Backup → Abgleich mit der Discord-Historie →
  Excel-Berichte → neuer Monat. War der Bot um Mitternacht offline, wird der Abschluss beim nächsten Start nachgeholt.
- **Neuberechnung mit Diff** – jeder Monat kann aus der Discord-Historie neu aufgebaut werden. Der Bot zeigt
  genau, welche Events hinzugekommen, geändert oder gelöscht wurden und wie sich die Punkte jedes Spielers ändern.
  Manuelle Korrekturen der Offiziere bleiben erhalten.
- **Excel-Berichte** (openpyxl) – farbig nach Normerfüllung, gruppiert nach Rollen, mit Links zu jedem Event.
- **Treuepunkte** – Kontostand, Überweisungen mit Gebühr an die Gildenkasse, kaufbare Ränge,
  Einzahlungs-, Auszahlungs- und Entschädigungsanträge mit Bestätigung durch Offiziere.
- **Offiziers-Panel** – dauerhafte Buttons (funktionieren auch nach einem Neustart), Diagnose und Reparatur der Datenbank.

## Architektur

```mermaid
flowchart LR
    D[Discord] -->|Events, Befehle, Buttons| C[Cogs]
    subgraph Bot
        C --> S[scanner]
        C --> MC[month_cycle]
        C --> A[admin / finances / ranks / Anträge]
        S --> M[months.py<br/>Regeln, Neuberechnung]
        MC --> M
        M --> DB[database.py<br/>einziger DB-Zugriff + Lock]
        A --> DB
        MC --> R[reports.py<br/>Excel]
    end
    DB --> SQL[(SQLite)]
    R --> X[Excel-Archive]
```

| Modul | Aufgabe |
|---|---|
| `main.py` | Start, Logging, Laden der Module, globale Fehlerbehandlung |
| `config.py` | Token aus `.env`, Server-IDs aus `guild_config.json` |
| `database.py` | Einzige Stelle mit Datenbankzugriff: Transaktionen, Lock, Schema, geprüfte Backups |
| `months.py` | Monatsgrenzen, Regel „was ist ein Event“, Neuberechnung mit Diff und Schutzmechanismen |
| `reports.py` | Excel-Berichte |
| `utils.py` | Rollen, Normberechnung, gemeinsame SQL-Logik für Spieler, Hilfsfunktionen |
| `cogs/` | Discord-Befehle und Buttons, nach Themen getrennt |

## Technische Entscheidungen

- **Ein Datenbank-Lock für alle Schreibzugriffe.** Scans, Buttons und geplante Aufgaben laufen gleichzeitig.
  Ein gemeinsamer `asyncio.Lock` in `database.py` verhindert „database is locked“-Fehler. Blockierende
  Operationen laufen über `run_locked()` in einem Worker-Thread, damit der Bot reaktionsfähig bleibt.
- **Atomare Kontobewegungen.** Abbuchungen prüfen den Kontostand direkt im SQL (`WHERE points >= ?`);
  eine Überweisung (Abbuchung, Gutschrift, Gebühr, Protokoll) ist eine einzige Transaktion.
  Ein Doppelklick kann den Kontostand nicht ins Minus bringen.
- **Geprüfte Backups.** Kopien entstehen über die SQLite-Backup-API, werden mit `PRAGMA integrity_check`
  und Zeilenzahlen geprüft und erst dann atomar ersetzt.
- **Schutz vor Datenverlust bei der Neuberechnung.** Fällt die Punktesumme um mehr als 20 %, wird nicht
  automatisch geschrieben. Nicht lesbare Kanäle behalten ihre alten Daten. Vor jeder Änderung wird ein Backup erstellt.
- **Dauerhafte Buttons ohne Zustand im Speicher.** Antragsdaten werden aus der Nachricht selbst gelesen,
  doppelte Bestätigungen werden über das Finanzprotokoll erkannt.
- **Konfiguration getrennt vom Code.** Keine IDs oder Tokens im Repository. Neue Aktivitätskanäle
  werden nur in der Konfiguration eingetragen; Datenbankspalten und Panel-Buttons entstehen automatisch.

## Installation

Voraussetzung: Python 3.11+

```bash
git clone https://github.com/Yuhai-D-dev/guild-activity-bot.git
cd guild-activity-bot
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

cp .env.example .env                                  # Token eintragen
cp guild_config.example.json guild_config.json        # IDs des eigenen Servers eintragen
python main.py
```

Im [Discord Developer Portal](https://discord.com/developers/applications) müssen für den Bot die
privilegierten Intents **Server Members** und **Message Content** aktiviert sein.

## Tests

```bash
pip install -r requirements-dev.txt
pytest
```

Die Tests laufen ohne Discord-Verbindung mit einer temporären Datenbank. Sie prüfen unter anderem die
Normberechnung, die Event-Regel, den Kontoschutz bei gleichzeitigen Abbuchungen, atomare Überweisungen,
Backups und die Neuberechnung eines Monats (neue, geänderte und gelöschte Events, Erhalt manueller
Korrekturen, Sperre bei starkem Punkteverlust). GitHub Actions führt sie bei jedem Push aus.

## Projektstruktur

```
├── main.py
├── config.py
├── database.py
├── months.py
├── reports.py
├── utils.py
├── cogs/
│   ├── scanner.py         Scans und automatische Aufnahme neuer Mitglieder
│   ├── month_cycle.py     Monatsabschluss, Neuberechnung, Status
│   ├── admin.py           Offiziers-Panel, Korrekturen, Archive, Diagnose
│   ├── finances.py        Kontostand, Überweisungen
│   ├── ranks.py           Kaufbare Ränge
│   ├── compensations.py   Entschädigungsanträge
│   ├── topup.py           Einzahlungsanträge
│   ├── withdraw.py        Auszahlungsanträge
│   └── help.py            Befehlsübersicht
├── tests/
├── guild_config.example.json
└── .env.example
```

## Mein Anteil

- Wartung und Weiterentwicklung nach Anforderungen des Auftraggebers
- Fehleranalyse im laufenden Betrieb anhand der Logs
- Migration des Bots auf einen neuen Server (Kostensenkung)
- Für diese Veröffentlichung: Refactoring (zentraler Datenbankzugriff, Konfiguration ohne IDs, Logging,
  Entfernen von Duplikaten und totem Code), automatisierte Tests und CI

Bei der Entwicklung habe ich KI-Werkzeuge unterstützend eingesetzt.
