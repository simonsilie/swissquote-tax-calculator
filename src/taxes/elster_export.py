from collections.abc import Callable
from typing import TYPE_CHECKING

import markdown

from taxes.elster_forms import KAP_LINES, kap_inv_rows, kap_rows
from taxes.money import Amount
from taxes.reporting import format_amount, format_unclassified_withholding_tax_warning

if TYPE_CHECKING:
    from taxes.result import Result


def _generate_markdown(result: Result, round_amount: bool) -> str:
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
    for line, label, amount in kap_rows(result):
        lines.append(f"| Anlage KAP | {line or '—'} | {label} | {fmt(amount)} |")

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
        for line, label, distribution in kap_inv_rows(result):
            rate = distribution.exemption_rate
            exemption = f"{rate:.0%}" if rate is not None else "—"
            taxable = distribution.taxable
            lines.append(
                f"| Anlage KAP-INV | {line or '—'} | {label} | {fmt(distribution.gross)} |"
                f" {exemption} | {fmt(taxable) if taxable is not None else '—'} |"
            )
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

    return "\n".join(lines)


def _render_pdf(html_content: str) -> bytes:
    import weasyprint

    pdf = weasyprint.HTML(string=html_content).write_pdf()
    if pdf is None:
        raise RuntimeError("WeasyPrint hat keine PDF-Daten geliefert.")
    return pdf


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


def build_elster_report(
    result: Result, *, round_amount: bool = False, pdf_renderer: Callable[[str], bytes] | None = None
) -> tuple[str, bytes]:
    content = _generate_markdown(result, round_amount)
    renderer = pdf_renderer if pdf_renderer is not None else _render_pdf
    return content, renderer(_md_to_html(content))
