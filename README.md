# Steuerauswertung Swissquote

Wertet Swissquote-Transaktionen für Anlage KAP und KAP-INV aus und erstellt einen ELSTER-Bericht. Die Auswertung umfasst Dividenden, Zinsen, Quellensteuer und realisierte Aktiengewinne und -verluste nach FIFO.

## Schnellstart

1. [uv installieren](https://docs.astral.sh/uv/getting-started/installation/) und im Projektordner `uv sync` ausführen.
2. Im [Swissquote-Webportal](https://trade.swissquote.ch) unter **Trading** → **Portfolio** → **Transaktionen** den Zeitraum wählen und die CSV exportieren. Das Tool erwartet den deutschsprachigen Standardexport mit Semikolon als Trennzeichen und Latin1-Encoding.
3. Die Auswertung per CLI oder Web-App starten. Für PDF-Exporte benötigt WeasyPrint [Pango](docs/calculation-reference.md#pdf-export).

```bash
uv run swissquote-tax-calculator transactions.csv
```

```bash
uv run swissquote-tax-app
```

In der Web-App unter `http://localhost:8501` die CSV hochladen und **Auswertung starten** wählen. Der ELSTER-Bericht steht als Markdown und PDF zum Download bereit.

## CLI-Optionen

| Option | Beschreibung |
| --- | --- |
| `--tax-year JAHR` | Steuerjahr auswählen, bei mehrjährigen Exporten erforderlich |
| `--output ORDNER` | ELSTER-Bericht und `details.csv` im angegebenen Ordner speichern |
| `--round` | Auf ganze Euro runden |
| `--no-details` | Transaktionsdetails in der Konsole ausblenden |

Ohne `--output` schreibt die CLI `tax_summary_elster.md` und `tax_summary_elster.pdf` ins aktuelle Arbeitsverzeichnis.

## Aktienverkäufe

Die CSV muss alle zugehörigen Käufe enthalten, auch aus Vorjahren. Bei einer mehrjährigen Historie das Steuerjahr mit `--tax-year` angeben.

```bash
uv run swissquote-tax-calculator transaktionshistorie.csv --tax-year 2025
```

## Quellensteuer

Für eigene ISIN-Regeln die [TOML-Vorlage](withholding-tax-rules.template.toml) als `withholding-tax-rules.toml` ins Arbeitsverzeichnis kopieren und anpassen. Die Regeln bestimmen, wie Abzüge eingeordnet und welche Beträge im ELSTER-Bericht als anrechenbar ausgewiesen werden.

## Wechselkurse

Das Tool lädt Tageskurse über frankfurter.dev und speichert sie ungerundet in `~/.cache/swissquote-tax/fx_rates_v2.json`. Der neue Dateiname sorgt dafür, dass früher gerundete Kurse neu geladen werden. Mit `SWISSQUOTE_TAX_OFFLINE=true` verwendet es stattdessen [hinterlegte Näherungswerte](docs/calculation-reference.md#exchange-rates).

Die [Berechnungsreferenz](docs/calculation-reference.md) beschreibt ISIN-Regeln, ELSTER-Zuordnung und CSV-Prüfungen.
