from collections.abc import Iterator
from dataclasses import dataclass

from taxes.money import Amount
from taxes.result import FundDistributionSummary, Result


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


def kap_rows(result: Result) -> Iterator[tuple[int | None, str, Amount]]:
    kap = KAP_LINES.get(result.tax_year)
    dividends = result.dividends
    if result.income_with_domestic_tax:
        yield (
            kap.income_with_domestic_tax if kap else None,
            "Kapitalerträge mit inländischem Steuerabzug",
            result.income_with_domestic_tax,
        )
    yield (
        kap.domestic_income if kap else None,
        "Inländische Kapitalerträge ohne inländischen Steuerabzug",
        dividends.total_domestic_shares_without_tax,
    )
    yield kap.foreign_income if kap else None, "Ausländische Kapitalerträge", result.foreign_capital_income
    if not result.stock_sales.transactions.is_empty():
        yield kap.stock_gains if kap else None, "Aktiengewinne", result.stock_sales.gains
        yield kap.stock_losses if kap else None, "Aktienverluste", abs(result.stock_sales.losses)
    if result.has_withholding_tax_data:
        tax = result.withholding_tax_summary
        yield kap.capital_gains_tax if kap else None, "Kapitalertragsteuer", tax.domestic_capital_gains_tax
        yield kap.solidarity_surcharge if kap else None, "Solidaritätszuschlag", tax.domestic_solidarity_surcharge
        yield kap.foreign_tax if kap else None, "Anrechenbare ausländische Quellensteuer", tax.foreign_creditable
    if dividends.income_with_unresolved_tax:
        yield None, "Dividenden mit ungeklärter Steuerzuordnung", dividends.income_with_unresolved_tax


def kap_inv_rows(result: Result) -> Iterator[tuple[int | None, str, FundDistributionSummary]]:
    funds = result.dividends.fund_distributions
    for kind, (line, label) in KAP_INV_DISTRIBUTIONS.items():
        if kind in funds:
            yield line if result.tax_year in KAP_LINES else None, label, funds[kind]
    if None in funds:
        yield None, "Fondsart ungeklärt", funds[None]
