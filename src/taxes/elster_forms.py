from dataclasses import dataclass


@dataclass(frozen=True)
class KapLines:
    income_with_domestic_tax: int
    domestic_income: int
    foreign_income: int
    stock_gains: int
    stock_losses: int
    capital_gains_tax: int
    solidarity_surcharge: int
    foreign_tax: int


# https://www.elster.de/eportal/helpGlobal?themaGlobal=help_est_ufa_10_2025
# https://www.elster.de/eportal/helpGlobal?themaGlobal=help_est_ufa_10_2026
KAP_LINES = {
    2025: KapLines(7, 18, 19, 20, 23, 37, 38, 41),
    2026: KapLines(7, 15, 16, 17, 19, 39, 40, 43),
}

KAP_INV_DISTRIBUTIONS = {
    "equity": (4, "Aktienfonds"),
    "mixed": (5, "Mischfonds"),
    "real_estate": (6, "Immobilienfonds"),
    "foreign_real_estate": (7, "Auslands-Immobilienfonds"),
    "other": (8, "Sonstige Investmentfonds"),
}


def line_label(line: int | None, label: str) -> str:
    return f"Zeile {line} - {label}" if line is not None else label
