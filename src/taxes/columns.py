"""Internal column names of the transaction frames.

The CSV loader renames the configured input columns to these names, so the
calculation never needs a column mapping. They equal the Swissquote export
headers, which keeps a standard CSV, the console output and the exports
unchanged.
"""

DATE = "Datum"
NAME = "Name"
TRANSACTION_TYPE = "Transaktionen"
CURRENCY = "Währung"
NET_AMOUNT = "Nettobetrag"
WITHHOLDING_TAX = "Kosten"
ISIN = "ISIN"
QUANTITY = "Anzahl"

NET_AMOUNT_EUR = "Nettobetrag_EUR"
GROSS_AMOUNT_EUR = "Bruttobetrag_EUR"
WITHHOLDING_TAX_EUR = "Quellensteuer_EUR"

FORM = "Formular"
FUND_TYPE = "Fundart"
SOURCE_COUNTRY = "Quellenstaat"
TAX_TREATMENT = "Steuerbehandlung"
CREDITABLE_TAX_EUR = "Anrechenbare_Quellensteuer_EUR"
EXCESS_TAX_EUR = "Nicht_anrechenbare_Quellensteuer_EUR"
DOMESTIC_CAPITAL_GAINS_TAX_EUR = "Inlaendische_Kapitalertragsteuer_EUR"
SOLIDARITY_SURCHARGE_EUR = "Solidaritaetszuschlag_EUR"
UNCLASSIFIED_TAX_EUR = "Nicht_klassifizierte_Steuer_EUR"

SALE_PROCEEDS_EUR = "Verkaufserloes_EUR"
ACQUISITION_COST_EUR = "Anschaffungskosten_EUR"
GAIN_LOSS_EUR = "Gewinn_Verlust_EUR"
