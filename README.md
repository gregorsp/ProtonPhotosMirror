# Proton Photos Mirror

Eine Desktop-Anwendung, die die **eigene Foto-Timeline aus Proton Drive einweg auf eine
lokale oder externe Festplatte spiegelt** – über die offizielle `proton-drive` CLI, mit
Delta-Sync, lokalem Index, Papierkorb, Zeitplan und System-Tray.

> **Drittanbieter-Anwendung – nicht von Proton unterstützt.** „Proton" ist eine Marke der
> Proton AG. Dieses Projekt steht in keiner Verbindung zu Proton.

> **Garantie: Die Cloud wird nur gelesen.** Erlaubt sind ausschließlich `version`,
> `auth login` (nur lokale Credentials), `filesystem list / --json` (Login-Probe),
> `photo timeline -d --json` und `photo download -c skip --json` – erzwungen über eine
> zentrale Allowlist ohne `shell=True`. Es gibt keinen Codepfad, der hochlädt, löscht,
> verschiebt oder umbenennt.

![Hauptfenster](docs/screenshot.png)

---

## Funktionen

| Bereich | Umsetzung |
|---|---|
| Cloud → lokal | UID-basierter Delta-Sync über `photo timeline` + gezielte `photo download`-Batches |
| Ablage | `YYYY/MM/<originalname>` (UTC), `undated/` für Fotos ohne Aufnahmezeit |
| Read-only | Strikte Kommando-Allowlist, jedes Ziel nur im Staging-Verzeichnis |
| Doppelte Namen | Kollisionssichere Namen (`name (2).jpg`), Zuordnung über UID in der DB |
| Live Photos | Video-Hälften werden über ihre UID nachgeladen (`IMG_1234.MOV`) |
| Abbruch/Robustheit | Staging + DB-Journal; nach Absturz/Shutdown wird beim Start automatisch nachgeladen |
| Prüfung | Dateigröße nach jedem Download, SHA-1 seitens der CLI, manueller SHA-1-Komplettlauf |
| Statistik | Anzahl/Größe auf Platte, heute neu, letzter Erfolg, nächster Lauf, Fehler, Papierkorb, freier Platz |
| GUI | CustomTkinter, Dark/Light/System, deutsche Beschriftungen, Live-Log |
| Tray | pystray; X-Button versteckt, Beenden über Tray-Menü |
| Zeitplan | 30 Min / 1 h / 6 h (Standard) / 24 h / bei Laufwerksanschluss, Pause 1–48 h |
| Sicherheit | Ein-Instanz-Sperre, Autostart optional, Log-Rotation, DB-Backups |

## Voraussetzungen

* Windows 10/11 oder Linux (X11; Tray unter Wayland ggf. ohne Status-Icon)
* Python 3.11 oder neuer
* Die offizielle Proton-Drive-CLI **≥ 0.9.0** – Download:
  <https://proton.me/download/drive/cli/index.html> (Windows: `proton-drive.exe`)
* Ein Proton-Konto mit Fotos

Getestet mit CLI `0.9.0`, Python 3.11 unter Windows 11.

## Installation

```bash
git clone <repo> && cd ProtonPhotosMirror
python -m venv .venv
# Windows
.venv\Scripts\pip install -r requirements.txt
# Linux/macOS
.venv/bin/pip install -r requirements.txt
```

Oder einfach:

* Windows: `start.bat` doppelklicken (legt die venv beim ersten Mal an)
* Linux: `./start.sh`

## Ersteinrichtung

1. CLI herunterladen, entpacken und den Pfad zur `proton-drive.exe` merken.
2. App starten → der Einrichtungsdialog erscheint.
3. CLI-Pfad wählen, **„Bei Proton anmelden"** klicken. Der Browser öffnet sich; nach dem
   Login speichert die CLI die Sitzung im Windows Credential Manager bzw. Keychain/libsecret.
4. Zielordner wählen (z. B. `D:\Fotos` oder `/mnt/backup/fotos`).
5. **„Jetzt spiegeln (nur neue Fotos laden)"** – der erste Lauf lädt die komplette Timeline.

Der Login-Status wird über einen lesenden Aufruf geprüft (`filesystem list / --json`);
ein `auth status` gibt es in der CLI nicht.

## Bedienung

* **Jetzt spiegeln** – startet einen Lauf; bereits vorhandene Fotos werden übersprungen.
* **Sync stoppen** – beendet den CLI-Prozess; im Zielordner bleibt keine halbe Datei.
* **Fehlgeschlagene wiederholen** – startet sofort einen Lauf, der offene Fotos erneut lädt.
* **Integrität prüfen** – vergleicht Größen (und optional SHA-1) aller indizierten Dateien.
* **Pause** – stoppt nur die Automatik (1–48 h oder bis morgen); manuelle Läufe bleiben möglich.
* **Log-Datei öffnen** – öffnet `<Ziel>/proton_mirror.log`, sonst die lokale Kopie.

Der Fortschrittsbalken ist determiniert: Die Anzahl fehlender Fotos ist vor dem Lauf bekannt,
und der Fortschritt innerhalb eines Batches wird aus dem Wachstum des Staging-Ordners
berechnet (die CLI selbst liefert bei einer Pipe keinen Fortschritt).

## Wie der Sync intern arbeitet

1. **Preflight** – CLI-Version ≥ 0.9.0, Login, Ziellaufwerk verbunden/beschreibbar,
   freier Platz ≥ fehlende Bytes + 2 GB Reserve.
2. **Timeline** – `photo timeline -d --json` liefert UID, Name, Klartextgröße, Aufnahmezeit,
   Tags, Album-Verknüpfungen und SHA-1.
3. **Plan** – Abgleich mit `sync_history.db` und der Platte:
   neu, fehlend, geändert (nur Warnung), verschwunden (Papierkorb), Live-Photo-Videos.
4. **Batches** – pro Monat max. 100 UIDs, Namensdubletten einzeln; Download in
   `<Ziel>/.proton-mirror/staging/…`.
5. **Verifikation** – jede Datei wird gegen die Sollgröße geprüft und erst dann atomar
   (`os.replace`) an ihren Platz verschoben und in der DB als „vorhanden" markiert.
6. **Abschluss** – Zähler gegen die CLI-Summary prüfen, Warnungen anzeigen, Lauf speichern,
   DB-Backup schreiben.

### Große Bibliotheken: die Timeline braucht Zeit

Die Timeline-Abfrage liefert eine einzige, sehr große JSON-Antwort – bei rund 57.000 Fotos
etwa 140 MB. Die CLI braucht dafür typischerweise **einige Minuten**, bei kaltem Cache auch
länger. Das ist kein Hänger: Die Statuszeile zeigt deshalb währenddessen die verstrichene
Zeit und die bereits empfangenen Megabytes, z. B.
`Lade Foto-Timeline … 2:14 min · 128,4 MB empfangen`.

Bleibt die Ausgabe 10 Minuten lang unverändert, gilt der Lauf als hängend und der
CLI-Prozess wird beendet. „Sync stoppen" bricht die Abfrage sofort ab und wird als
*unterbrochen* – nicht als Netzwerkfehler – verbucht.

### Fehlgeschlagene Läufe werden nicht im Sekundentakt wiederholt

Scheitert ein automatischer Lauf (abgelaufener Login, Cloud nicht erreichbar), wird der
nächste Versuch hinausgeschoben: 5, 10, 20, 40 Minuten, danach höchstens stündlich. Ein
abgelaufener Login pausiert die Automatik für 6 Stunden, weil Wiederholen dort nicht hilft.
Der nächste Termin steht in der Karte „Nächster geplanter Lauf"; „Fortsetzen", eine neue
Anmeldung oder das erneute Einschalten der Automatik hebt die Sperre sofort auf.

### Abbruch, Shutdown, Stromausfall

Der Auftrag steht **vor** dem Download dauerhaft in SQLite; geschrieben wird nur ins Staging.
Bricht der Lauf ab (Stopp, Kill, Herunterfahren, Stromausfall), wird beim nächsten Start:

* der alte Lauf als „unterbrochen" markiert,
* altes Staging gelöscht,
* jedes nicht als „vorhanden" markierte Foto erneut geladen,
* jede vorhandene Datei gegen ihre Sollgröße geprüft.

Deshalb liegt im Zielordner nie eine angefangene Datei – unabhängig davon, ob die App noch
aufräumen konnte.

## Wo die Daten liegen

| Inhalt | Windows | Linux |
|---|---|---|
| `config.json`, `sync_history.db`, Logs | `%APPDATA%\ProtonPhotosMirror` | `~/.config/proton-photos-mirror` |
| DB-Backups | `<APPDATA>\ProtonPhotosMirror\backups` | `~/.config/proton-photos-mirror/backups` |
| Ziel-Log | `<Ziel>\proton_mirror.log` (5 MB × 3) | `<Ziel>/proton_mirror.log` |
| Papierkorb | `<Ziel>\_gelöscht\<Datum>\…` | `<Ziel>/_gelöscht/<Datum>/…` |
| Staging | `<Ziel>\.proton-mirror\staging` | `<Ziel>/.proton-mirror/staging` |

## Warnungen und Abgleich

Die App meldet sichtbar (Banner + Log):

1. DB sagt „vorhanden", Datei fehlt oder hat die falsche Größe → wird nachgeladen.
2. Foto ist neu in der Cloud → wird geladen.
3. Foto ist aus der Cloud verschwunden → landet in `_gelöscht` (ab 20 Dateien oder 5 % der
   Sammlung erst nach Bestätigung; im Automatikbetrieb wird dann nicht verschoben).
4. Die CLI-Summary weicht von den eigenen Zählern ab → Warnung.
5. Ein Foto wurde in der Cloud geändert (gleiche UID, andere Größe) → **nicht** überschreiben,
   nur melden.

## Grenzen und bewusste Entscheidungen

* **CLI-Version:** Die App ist auf die Flag-Syntax von 0.9.x ausgelegt. Ältere Versionen werden
  mit klarer Meldung abgelehnt; bei künftigen Änderungen muss der Wrapper angepasst werden.
* **Rate-Limits:** Proton warnt vor häufigen rekursiven Abfragen. Standard ist daher 6-stündlich;
  30 Minuten sind wählbar, aber mit Warnung verbunden.
* **Keine mtime-Erhaltung:** Die CLI setzt die aktuelle Zeit; Aufnahmezeit steht in der DB und
  im Ordnernamen.
* **Doppelte Dateinamen** sind in der Timeline möglich. Sie werden lokal mit ` (2)` etc.
  unterschieden; die DB ordnet jede Datei ihrer UID zu.
* **Live Photos:** Die CLI lädt nur das Hauptfoto. Die App lädt die Video-Hälfte einzeln nach
  (etwas langsamer, da pro Video ein CLI-Aufruf nötig ist).
* **Alben** werden nur als Metadaten in der DB geführt, nicht als zusätzliche Ordnerkopien.
* **Geteilte Fotos** (`/photos-shared-with-me`) werden in dieser Version nicht gespiegelt.
* **Linux-Tray** ist „best effort"; ohne Tray minimiert der X-Button in die Taskleiste.
* **Keine Cloud-Änderungen**, keine Zwei-Wege-Synchronisation, kein Löschen lokaler Fotos.

## Entwicklung

```bash
.venv\Scripts\pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest          # 58 Tests, keine Cloud/kein Login nötig
```

Die Tests nutzen `tests/fake_cli.py`, eine steuerbare Fake-CLI (Erfolg, Einzelfehler,
Abbruch mitten im Schreiben, langsame Downloads, Auth-Fehler, alte Version).

Weitere Befehle:

```bash
python -m proton_photos_mirror --check     # headless: CLI, Login, Ziel prüfen (JSON)
python -m proton_photos_mirror --tray      # minimiert starten
python -m proton_photos_mirror --version
```

### Projektstruktur

```
proton_photos_mirror/
  app.py            Orchestrierung, Statistik, Status
  cli.py            Allowlist + Subprozess + JSON-Auswertung
  config.py         config.json inkl. Migration/Validierung
  db.py             SQLite-Schema, Journal, Backups
  downloader.py     Batches, Staging, Verifikation, Promotion
  planner.py        Delta-Planung
  recovery.py       Index-Wiederaufbau nach DB-Verlust
  scheduler.py      Intervalle, Pause, Catch-up, Laufwerkserkennung
  trash.py          `_gelöscht`-Verschiebung mit Schwelle
  verify.py         Größen-/SHA-1-Prüfung
  workers.py        Hintergrund-Threads + Event-Queue
  ui/               Hauptfenster, Wizard, Tray, Theme
tests/              pytest + Fake-CLI
tools/smoke_gui.py  manueller GUI-Smoketest
```

### EXE bauen (Windows)

```powershell
powershell -ExecutionPolicy Bypass -File .\build_exe.ps1
# Ergebnis: dist\ProtonPhotosMirror\ProtonPhotosMirror.exe (One-Dir, ca. 43 MB)
```

Der Ordner `dist\ProtonPhotosMirror\` muss beim Verteilen vollständig kopiert werden
(EXE + `_internal`). Alternativ liegt nach dem Build ein ZIP unter
`dist\ProtonPhotosMirror-0.1.0-win64.zip`.

## Fehlerbehebung

| Meldung | Ursache / Lösung |
|---|---|
| „You need to login first" | Login abgelaufen → „Bei Proton anmelden". |
| Login-Browser öffnet nicht | Der Anmeldelink erscheint im Einrichtungsdialog (und im Live-Log) und lässt sich dort kopieren oder mit „Im Browser öffnen" aufrufen. |
| „CLI ist zu alt" | Version < 0.9.0 → neue CLI herunterladen. |
| „Ziellaufwerk ist nicht verbunden" | Externe Platte anschließen; im Automatikbetrieb wartet die App. |
| „Nicht genug Speicherplatz" | Platz schaffen oder Reserve in `config.json` senken. |
| „Lade Foto-Timeline …" steht lange | Bei großen Bibliotheken normal (siehe oben); die Statuszeile zeigt Zeit und empfangene MB. |
| „Die CLI hat nicht mehr geantwortet" | 10 Minuten ohne Ausgabe → Prozess beendet; der Lauf wird beim nächsten Termin wiederholt. |
| Tray fehlt unter Linux | Status-Icon-Unterstützung (AppIndicator) installieren; die App bleibt über die Taskleiste bedienbar. |
| Index verloren | Die App rekonstruiert ihn beim nächsten Lauf heuristisch (Name + Größe + Monat) aus der Platte. |

## Lizenz / Nutzung

Der Quellcode dieses Projekts darf frei verwendet werden. Die Proton-Drive-CLI und das
zugehörige SDK unterliegen den Bedingungen von Proton; die SDK-Dokumentation weist darauf hin,
dass sie noch nicht für produktive Drittanbieter-Nutzung freigegeben ist. Nutzung auf eigenes
Risiko – die App verändert die Cloud nicht, aber ein Backup sollte man trotzdem nie nur an
einer Stelle haben.
