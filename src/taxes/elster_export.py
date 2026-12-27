from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

import markdown
from loguru import logger

from taxes.elster_forms import KAP_INV_DISTRIBUTIONS, KAP_LINES
from taxes.money import Amount
from taxes.reporting import format_amount, format_unclassified_withholding_tax_warning

if TYPE_CHECKING:
    from taxes.result import Result


def _generate_markdown(output_dir: Path, result: Result, round_amount: bool) -> Path:
    tax_year = result.tax_year
    dividends = result.dividends
    stock_gains = result.stock_sales.gains
    stock_losses = abs(result.stock_sales.losses)
    withholding_tax_summary = result.withholding_tax_summary

    def fmt(value: Amount) -> str:
        return format_amount(value, round_amount)

    kap = KAP_LINES.get(tax_year)
    lines = [f"# ELSTER Tax Mapping Guide — Steuerjahr {tax_year}", ""]
    if kap is None:
        lines.extend(["> Für dieses Steuerjahr sind keine ELSTER-Formularzeilen geprüft.", ""])
    else:
        lines.extend(["> Die Beträge stehen bei den zugehörigen ELSTER-Formularzeilen.", ""])

    warning = format_unclassified_withholding_tax_warning(withholding_tax_summary.unclassified, round_amount)
    if warning is not None:
        lines.extend([f"> **Warnung:** {warning}", ""])

    lines.extend(
        [
            "## Anlage KAP — Kapitalerträge und Steuerabzugsbeträge",
            "",
            "| Formular | Zeile | Bezeichnung | Betrag |",
            "|----------|-------|-------------|--------|",
        ]
    )
    if result.income_with_domestic_tax:
        line = kap.income_with_domestic_tax if kap else "—"
        amount = fmt(result.income_with_domestic_tax)
        lines.append(f"| Anlage KAP | {line} | Kapitalerträge mit inländischem Steuerabzug | {amount} |")

    entries = (
        (
            kap.domestic_income if kap else None,
            "Inländische Kapitalerträge ohne inländischen Steuerabzug",
            dividends.total_domestic_shares_without_tax,
        ),
        (kap.foreign_income if kap else None, "Ausländische Kapitalerträge", result.foreign_capital_income),
        (kap.stock_gains if kap else None, "Aktiengewinne", stock_gains),
        (kap.stock_losses if kap else None, "Aktienverluste", stock_losses),
        (
            kap.capital_gains_tax if kap else None,
            "Kapitalertragsteuer",
            withholding_tax_summary.domestic_capital_gains_tax,
        ),
        (
            kap.solidarity_surcharge if kap else None,
            "Solidaritätszuschlag",
            withholding_tax_summary.domestic_solidarity_surcharge,
        ),
        (
            kap.foreign_tax if kap else None,
            "Anrechenbare ausl. Quellensteuer",
            withholding_tax_summary.foreign_creditable,
        ),
    )
    for line, label, amount in entries:
        lines.append(f"| Anlage KAP | {line or '—'} | {label} | {fmt(amount)} |")

    if dividends.income_with_unresolved_tax:
        amount = fmt(dividends.income_with_unresolved_tax)
        lines.append(f"| Anlage KAP | — | Dividenden mit ungeklärter Steuerzuordnung | {amount} |")

    lines.extend(
        [
            "",
            f"Ausländische Kapitalerträge = Dividenden {fmt(dividends.total_foreign_shares)}"
            f" + Ausländische Zinsen {fmt(result.interest.income_without_domestic_tax)}"
            f" + Aktiengewinne {fmt(stock_gains)}"
            f" − Aktienverluste {fmt(stock_losses)}.",
            "",
        ]
    )
    if withholding_tax_summary.foreign_creditable_by_country:
        lines.extend(["| Land | Anrechenbare Quellensteuer |", "|------|---------------------------|"])
        for country, amount in withholding_tax_summary.foreign_creditable_by_country:
            lines.append(f"| {country} | {fmt(amount)} |")
        lines.append("")

    if withholding_tax_summary.foreign_excess > 0:
        lines.extend(
            [
                f"**Nicht anrechenbarer Steuerüberhang:** {fmt(withholding_tax_summary.foreign_excess)}",
                "",
            ]
        )

    lines.extend(
        [
            "## Anlage KAP-INV — Ausschüttungen vor Teilfreistellung",
            "",
            f"Bruttoausschüttungen insgesamt: {fmt(dividends.total_funds)}",
            "",
        ]
    )
    if dividends.fund_distributions:
        lines.extend(
            [
                "| Formular | Zeile | Fondsart | Bruttoausschüttung | Teilfreistellung | Steuerpflichtig |",
                "|----------|-------|----------|-------------------|-----------------|-----------------|",
            ]
        )
        for fund_type, (line, label) in KAP_INV_DISTRIBUTIONS.items():
            distribution = dividends.fund_distributions.get(fund_type)
            if (
                distribution is not None
                and distribution.exemption_rate is not None
                and (taxable := distribution.taxable) is not None
            ):
                lines.append(
                    f"| Anlage KAP-INV | {line if kap else '—'} | {label} | {fmt(distribution.gross)} |"
                    f" {distribution.exemption_rate:.0%} | {fmt(taxable)} |"
                )
        if None in dividends.fund_distributions:
            gross = fmt(dividends.fund_distributions[None].gross)
            lines.append(f"| Anlage KAP-INV | — | Fondsart ungeklärt | {gross} | — | — |")
        lines.append("")

    lines.extend(["## Rückforderung Schweizer Verrechnungssteuer (Nicht-ELSTER)", ""])
    if withholding_tax_summary.swiss_refundable > 0:
        lines.extend(
            [
                f"> **Rückforderbarer Betrag: `{fmt(withholding_tax_summary.swiss_refundable)}`**",
                "",
                "Die Schweizer Verrechnungssteuer wird bei Schweizer Titeln (CH-ISIN) mit 35% auf"
                " Ausschüttungen erhoben. Davon sind gemäß DBA Schweiz-Deutschland"
                " maximal 15% in Deutschland anrechenbar. Die verbleibenden 20%"
                " müssen **separat** über das Formular eF85 direkt bei der"
                " **Eidgenössischen Steuerverwaltung (ESTV)** zurückgefordert werden.",
                "",
                "**Vorgehen:**",
                "1. Formular eF85 online ausfüllen: [www.estv.admin.ch](https://www.estv.admin.ch)",
                "2. Belege der Schweizer Depotbank (Swissquote) über einbehaltene Verrechnungssteuer beifügen",
                "3. Ansässigkeitsbescheinigung des deutschen Finanzamts (Formular S1/RZ-430) einreichen",
                "4. Antragsfrist: 3 Jahre nach Ablauf des Kalenderjahres der Fälligkeit",
                "",
            ]
        )
    else:
        lines.append("Keine Schweizer Verrechnungssteuer über die 15%-DBA-Grenze hinaus angefallen.")
        lines.append("")

    md_path = output_dir / "tax_summary_elster.md"
    md_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.write_text("\n".join(lines), encoding="utf-8")
    logger.info(f"ELSTER mapping exported to {md_path}")
    return md_path


def _render_pdf(html_content: str, pdf_path: Path) -> None:
    """Native PDF rendering boundary, loaded only when a PDF is requested."""
    import weasyprint

    weasyprint.HTML(string=html_content).write_pdf(pdf_path)


def _generate_pdf(md_path: Path, pdf_renderer: Callable[[str, Path], None] | None = None) -> Path:
    html_content = _md_to_html(md_path.read_text(encoding="utf-8"))
    pdf_path = md_path.with_suffix(".pdf")
    renderer = pdf_renderer if pdf_renderer is not None else _render_pdf
    renderer(html_content, pdf_path)
    logger.info(f"ELSTER mapping PDF exported to {pdf_path}")
    return pdf_path


def _md_to_html(markdown_text: str) -> str:
    md = markdown.Markdown(extensions=["tables"])
    body = md.convert(markdown_text)
    return f"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="utf-8">
<title>ELSTER Tax Mapping Guide</title>
<style>
    body {{ font-family: Arial, sans-serif; max-width: 800px; margin: 0 auto; padding: 20px; color: #1a1a1a; }}
    h1 {{ border-bottom: 3px solid #005aa0; padding-bottom: 10px; }}
    h2 {{ border-bottom: 1px solid #ccc; padding-bottom: 5px; margin-top: 30px; }}
    h3 {{ margin-top: 20px; }}
    blockquote {{ background: #f5f8ff; border-left: 4px solid #005aa0; padding: 10px 15px; margin: 10px 0; }}
    table {{ border-collapse: collapse; width: 100%; margin: 15px 0; }}
    th, td {{ border: 1px solid #ddd; padding: 8px 12px; text-align: left; }}
    th {{ background: #005aa0; color: white; }}
    tr:nth-child(even) {{ background: #f9f9f9; }}
    code {{ background: #f0f0f0; padding: 2px 5px; border-radius: 3px; }}
    hr {{ border: none; border-top: 1px solid #ccc; margin: 30px 0; }}
</style>
</head>
<body>
{body}
</body>
</html>"""


def export_elster_mapping(
    output_dir: Path,
    result: Result,
    *,
    round_amount: bool = False,
    pdf_renderer: Callable[[str, Path], None] | None = None,
) -> Path:
    """Generate an ELSTER form mapping guide as Markdown and PDF.

    The output file ``tax_summary_elster.md`` lists amounts with form lines for verified tax years.
    ``pdf_renderer`` can replace the native renderer without changing Markdown generation.
    """
    md_path = _generate_markdown(output_dir, result, round_amount)

    _generate_pdf(md_path, pdf_renderer)

    return md_path


def summary_downloads(
    result: Result, *, round_amount: bool = False, pdf_renderer: Callable[[str, Path], None] | None = None
) -> tuple[bytes, bytes]:
    with TemporaryDirectory() as directory:
        md_path = export_elster_mapping(Path(directory), result, round_amount=round_amount, pdf_renderer=pdf_renderer)
        return md_path.read_bytes(), md_path.with_suffix(".pdf").read_bytes()
