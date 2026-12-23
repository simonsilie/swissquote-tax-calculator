# Steuerauswertung Swissquote

Python-Skript zur Auswertung von Swissquote-Transaktions-CSVs für die deutsche Steuererklärung (Anlage KAP / KAP-INV).

## Entwicklung

Für Python-Code und Tests gelten die [Python coding guidelines](docs/python-coding-guidelines.md).

```bash
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked pyrefly check
uv run --locked pytest -m "not integration"
uv run --locked pytest -m integration
# Beide Testsuiten gemeinsam
uv run --locked pytest
```

Integrationstests verwenden temporäre Verzeichnisse und Offline-Wechselkurse bzw. injizierte
Netzwerkantworten. Sie benötigen weder persönliche Konfiguration noch externe Dienste.
Exporttests verwenden einen Fake für den nativen PDF-Renderer; die tatsächliche PDF-Darstellung
wird von diesen Tests nicht geprüft.

## Features

- **Automatische Jahreserkennung** aus den Transaktionsdaten
- **Tagesaktuelle Wechselkurse** – lädt den Kurs für das exakte Transaktionsdatum
- **Validierung** der CSV (fehlende Werte, unbekannte Währungen, Mehrjahres-Check)
- Wechselkurs-Umrechnung (EUR/USD, EUR/CHF, EUR/EUR)
- Ausgabe für Anlage KAP-INV (Dividenden) und Anlage KAP (Zinsen)
- Erfassung einbehaltener Quellensteuer mit Umrechnung in EUR für die Anrechnung in ELSTER
- **Realisierte Gewinne und Verluste aus Aktienverkäufen** mit FIFO-Anschaffungskosten
- CSV-Export der Details
- **Persistenter Cache** für Wechselkurse (`~/.cache/swissquote-tax/fx_rates.json`)

## Installation (uv empfohlen)

```bash
# uv installieren (falls nicht vorhanden)
brew install uv  # macOS
# oder: curl -LsSf https://astral.sh/uv/install.sh | sh

# System-Abhängigkeiten für PDF-Export via WeasyPrint
brew install pango                          # macOS
sudo apt install libpango-1.0-0             # Ubuntu / Debian
sudo dnf install pango                      # Fedora / RHEL
sudo pacman -S pango                        # Arch Linux

# Abhängigkeiten installieren
uv sync
```

## Transaktions-CSV exportieren

1. Melden Sie sich im [Swissquote-Webportal](https://trade.swissquote.ch) an
2. Navigieren Sie zu **Trading** → **Portfolio** → **Transaktionen**
3. Wählen Sie den gewünschten Zeitraum (z.B. 01.01. bis 31.12.)
4. Klicken Sie auf **Exportieren** und wählen Sie **CSV**
5. Der Download liefert eine Semikolon-getrennte Datei im Latin1-Encoding

## Nutzung

### CLI

```bash
uv run swissquote-tax-calculator transactions.csv [OPTIONEN]
```

### Web-Oberfläche

Zusätzlich zur Kommandozeile steht eine browserbasierte Oberfläche zur Verfügung:

```bash
uv run swissquote-tax-app
```

Die Anwendung öffnet sich unter `http://localhost:8501`. In der Seitenleiste können Steuerjahr und Rundung konfiguriert werden. Nach dem Hochladen der CSV-Datei und einem Klick auf **Auswertung starten** werden die Ergebnisse in übersichtlichen Metriken dargestellt:

- Dividenden nach Formularen (Anlage KAP und KAP-INV)
- Ausländische Zinsen
- Anrechenbare Quellensteuer mit Aufteilung nach Ländern
- Deutsche Kapitalertragsteuer und Solidaritätszuschlag
- Realisierte Gewinne/Verluste aus Aktienverkäufen (FIFO)

Die Transaktionsdetails sind in einem aufklappbaren Bereich mit Tabs für Dividenden, Zinsen, Quellensteuer-Buchungen und Aktienverkäufe einsehbar. Der ELSTER-Mapping-Guide kann als Markdown und PDF heruntergeladen werden.

### Pflichtargument

- `transactions.csv` — Export aus Swissquote (Semikolon-getrennt, Latin1)

### Optionen

| Option | Beschreibung |
| -------- | ---------- |
| `--tax-year JAHR` | Steuerjahr auswählen, erforderlich bei mehrjährigen Exporten |
| `--output ORDNER` | ELSTER-Bericht und `details.csv` im angegebenen Ordner speichern |
| `--round` | Auf ganze Euro runden |
| `--no-details` | Transaktionsdetails in der Konsole ausblenden |

Ohne `--output` schreibt die CLI nur `tax_summary_elster.md` und `tax_summary_elster.pdf` ins aktuelle Arbeitsverzeichnis.
Die CLI unterstützt ausschließlich den deutschsprachigen Swissquote-Standardexport. Spaltennamen,
Transaktionstypen, Trennzeichen und Encoding sind fest vorgegeben.

### Quellensteuer-Regeln nach ISIN

Die Spalte `Kosten` im Swissquote-Standardexport kann ausländische Quellensteuer, deutsche
Kapitalertragsteuer oder andere Kosten enthalten. Damit nur tatsächlich anrechenbare ausländische
Quellensteuer in Anlage KAP berücksichtigt wird, wird sie in einer lokalen TOML-Datei klassifiziert.

```bash
cp withholding-tax-rules.template.toml withholding-tax-rules.toml
# withholding-tax-rules.toml für die eigenen ISIN-Präfixe und Ausnahmen ergänzen
uv run swissquote-tax-calculator transactions.csv
```

Eine `withholding-tax-rules.toml` im aktuellen Arbeitsverzeichnis wird automatisch geladen.

`[[country]]`-Regeln gelten für die ersten zwei Zeichen der ISIN, beispielsweise `DE`, `CH` oder `FR`.
Eine `[[security]]`-Regel für eine konkrete ISIN überschreibt immer die Länderregel. Beide Regeltypen
enthalten den Quellenstaat, die Abzugsart und den maximal anrechenbaren Anteil der Bruttodividende.
`domestic` setzt den Höchstbetrag immer auf `0.0`; `foreign` begrenzt die Anrechnung auf
`Bruttodividende × max_creditable_rate`. Übersteigende ausländische Steuer sowie nicht klassifizierte
Beträge werden separat ausgegeben. Als `domestic` klassifizierte Abzüge werden separat als
anrechenbare deutsche Kapitalertragsteuer (Anlage KAP 2025, Zeile 37) und anrechenbarer
Solidaritätszuschlag (Zeile 38) ausgewiesen. Für 2026 sind es die Zeilen 39 und 40. Die Aufteilung erfolgt
im Verhältnis von Kapitalertragsteuer und Soli und setzt voraus, dass der Abzug keine Kirchensteuer
enthält. Die Regelwerte müssen gegen Steuerbescheinigung und aktuelles DBA geprüft werden.
Das ISIN-Präfix ist nur ein sinnvoller Standardwert: Bei ETFs, international vergebenen ISINs wie `XS...`
und abweichender Besteuerung ist eine konkrete `[[security]]`-Ausnahme erforderlich.

Mit dem optionalen Feld `instrument` wird zwischen Formularen unterschieden: `instrument = "fund"`
weist die Ausschüttung der **Anlage KAP-INV** zu (Investmentfonds/ETFs), der Standard `"share"`
ordnet die Dividende der **Anlage KAP** zu (Einzelaktien). Ohne passende Regel gilt `share`; ETFs
müssen daher per `[[security]]`-Regel mit `instrument = "fund"` markiert werden. Fehlt `fund_type`,
erscheint die Bruttoausschüttung mit ungeklärter Fondsart ohne Formularzeile und Teilfreistellung.

Dividenden deutscher Aktien mit inländischem Steuerabzug erscheinen in **Anlage KAP Zeile 7**.
Ohne diesen Abzug werden deutsche Dividenden 2025 in Zeile 18 und 2026 in Zeile 15 ausgewiesen.
Ausländische Dividenden fließen 2025 in Zeile 19 und 2026 in Zeile 16 ein.

Beträge aus `Kosten` bleiben ohne passende Regel auch bei deutschen ISINs steuerlich ungeklärt.
Separate Quellensteuer-Buchungen (Steuerrückbehalt, Quellensteuer, Withholding Tax)
werden ebenfalls klassifiziert. Inländische Abzüge werden als Kapitalertragsteuer und Soli ausgewiesen.
Steuererstattungen mindern die Summe der inländischen Abzüge. Ein eindeutig zuordenbares Vollstorno
gleicht den Abzug in der Buchungswährung aus, auch wenn der Abzug in `Kosten` steht und die Tageskurse
der Buchungen abweichen.
Eine separate inländische Steuerbelastung zählt für Zeile 7 zur Dividende derselben ISIN am selben
Kalendertag, sofern die Zuordnung eindeutig ist. Gibt es im Steuerjahr nur eine Dividende zur ISIN,
kann der Buchungstag abweichen. Bei mehrdeutiger Zuordnung weist der Bericht die betroffenen
Dividenden als ungeklärt ohne Formularzeile aus. Ausländische Abzüge ohne zugehörigen Bruttobetrag bleiben ungeklärt.

### Wechselkurse

#### Tageskurse

Das Skript lädt für **jede Transaktion** den Wechselkurs des exakten Transaktionsdatums von der frankfurter.dev API.

- Vorteil: Korrekte steuerliche Bewertung pro Transaktion
- Caching: Kurse werden lokal in `~/.cache/swissquote-tax/fx_rates.json` gespeichert (keine doppelten API-Aufrufe)
- Fehler beim API-Aufruf, ungültige Kurse und Cache-Fehler brechen die Berechnung mit einer Fehlermeldung ab.
- Nur mit `SWISSQUOTE_TAX_OFFLINE=true` werden hinterlegte, ungefähre Jahreskurse verwendet; fehlende Kurse führen auch dann zum Abbruch.

### Beispiel

```bash
# Tageskurse - nutzt Cache automatisch
uv run swissquote-tax-calculator transactions-from-01012025-to-31122025.csv --no-details

# Verkauf 2025 mit Anschaffungskosten aus Vorjahren
uv run swissquote-tax-calculator transaktionshistorie.csv --tax-year 2025
```

### Aktienverkäufe

Für `Verkauf`-Transaktionen berechnet das Skript den realisierten Betrag mit dem FIFO-Verfahren:

$$\text{Gewinn/Verlust} = \text{Nettoverkaufserlös in EUR} - \text{anteilige Anschaffungskosten in EUR}$$

`Nettobetrag` berücksichtigt damit auch die im Swissquote-Export ausgewiesenen Kauf- und Verkaufskosten. Kauf- und Verkaufstransaktionen werden über die ISIN zugeordnet. Für einen Verkauf müssen alle zugehörigen Kauftranchen, auch aus Vorjahren, in der Eingabedatei enthalten sein. Bei einer mehrjährigen Historie ist `--tax-year` erforderlich; die Auswertung gibt dann nur Verkäufe, Dividenden und Zinsen des gewählten Jahres aus. Der mehrjährige Import wird nur im Tageskursmodus unterstützt.

Aktienverluste werden separat ausgewiesen, damit sie nicht versehentlich mit anderen Kapitalerträgen verrechnet werden. Die endgültige Zuordnung zu den Zeilen der jeweils aktuellen Anlage KAP sollte gegen das Formular des Steuerjahres geprüft werden.

### Anlage KAP

Bei einer Swissquote-Transaktion ohne deutschen Kapitalertragsteuerabzug gehören Aktienverkäufe in die **Anlage KAP**, nicht in die Anlage KAP-INV. Das Skript gibt deshalb zusätzlich zum Nettoergebnis getrennte Aktiengewinne und Aktienverluste aus:

- Enthält die CSV keine `Verkauf`-Transaktionen, ist für Aktienverkäufe keine Eintragung erforderlich.
- Das Nettoergebnis aus den Verkäufen ist bei den Kapitalerträgen ohne inländischen Steuerabzug zu berücksichtigen.
- Aktiengewinne und Aktienverluste werden separat ausgewiesen, da Aktienverluste nur mit Gewinnen aus Aktienveräußerungen verrechnet werden dürfen.

Die ausländischen Kapitalerträge enthalten auch Aktiengewinne und -verluste. Für 2025 stehen die Gesamtsumme, die darin enthaltenen Aktiengewinne und die Aktienverluste in den Zeilen 19, 20 und 23. Für 2026 sind es die Zeilen 16, 17 und 19. Für andere Jahre gibt die Anwendung Beträge ohne Formularzeilen aus.

### Quellensteuer

Im Swissquote-Standardexport wird die einbehaltene Quellensteuer in der Spalte `Kosten` geführt; diese verwendet das Skript standardmäßig. Der Betrag wird mit demselben Tages- oder Jahreskurs wie der zugehörige Ertrag in EUR umgerechnet. Negative Abzüge im CSV-Export werden als positiver Betrag ausgewiesen. Die Anrechnung in Anlage KAP (Zeile 41 für 2025, Zeile 43 für 2026) erfolgt jedoch nur mit einer passenden ISIN-Regel aus `withholding-tax-rules.toml`.

Die ausgewiesenen Dividenden- und Zinserträge sind **Bruttobeträge** vor Quellensteuerabzug: Das Skript rechnet die einbehaltene Steuer aus `Kosten` wieder auf den Nettobetrag auf (`Bruttobetrag_EUR = Nettobetrag_EUR + Quellensteuer_EUR`), da für die deutsche Steuererklärung der Bruttoertrag anzugeben und die Steuer separat anzurechnen ist.

- Quellensteuer auf Dividenden und Zinsen zusammen für Anlage KAP

Die endgültige Anrechenbarkeit und die Felder des aktuellen ELSTER-Formulars sind vor Abgabe zu prüfen.

## Validierungen

Mit `--tax-year` prüft das Skript die Datumsangaben aller Zeilen und validiert Beträge,
Stückzahlen und Währungen für das gewählte Jahr und die Vorjahre.

Das Skript prüft automatisch:

- Ohne `--tax-year` sind alle Datumsangaben im gleichen Jahr
- Für Verkäufe sind ISIN und Anzahl gesetzt; der FIFO-Bestand enthält ausreichend Stücke
- Keine fehlenden Werte in Pflichtspalten (Typ, Währung, Betrag)
- Alle Währungen haben einen konfigurierten FX-Kurs
- Bei Fehlern bricht das Skript mit eindeutiger Fehlermeldung ab

## Standard-Wechselkurse (EZB ca.)

| Jahr | USD (1 EUR = ...) | CHF (1 EUR = ...) |
|------|-------------------|-------------------|
| 2025 | 1.05              | 0.93              |
| 2024 | 1.0825            | 0.9525            |
| 2023 | 1.0812            | 0.9718            |
| 2022 | 1.0534            | 1.0048            |
| 2021 | 1.1829            | 1.0811            |
| 2020 | 1.1421            | 1.0706            |
