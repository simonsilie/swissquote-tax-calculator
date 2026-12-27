from itertools import batched
import subprocess
import tempfile
from hashlib import sha256
from pathlib import Path

import streamlit as st

from taxes.elster_export import summary_downloads
from taxes.presenter import (
    DetailsView,
    Metric,
    ResultsView,
    build_details_view,
    build_results_view,
)
from taxes.result import Result
from taxes.service import TaxConfig, calculate_taxes


def _metric_row(metrics: tuple[Metric, ...]) -> None:
    columns = st.columns(len(metrics))
    for column, metric in zip(columns, metrics, strict=True):
        with column:
            st.metric(metric.label, metric.value)


def _display_results(view: ResultsView) -> None:
    for title, metrics in (
        ("Anlage KAP", view.kap),
        ("Anlage KAP-INV – Ausschüttungen vor Teilfreistellung", view.kap_inv),
        ("Aufschlüsselung", view.breakdown),
    ):
        if metrics:
            st.subheader(title)
            for row in batched(metrics, 3, strict=False):
                _metric_row(row)
    if view.country_breakdown:
        st.dataframe(
            [{"Land": country, "Anrechenbare Quellensteuer": amount} for country, amount in view.country_breakdown],
            width="stretch",
        )
    for note in view.notes:
        st.info(note)
    if view.unclassified_note:
        st.warning(view.unclassified_note)


def _display_details(view: DetailsView) -> None:
    tabs = st.tabs([tab.title for tab in view.tabs])
    for tab, detail in zip(tabs, view.tabs, strict=True):
        with tab:
            if detail.transactions.is_empty():
                st.info("Keine Einträge")
            else:
                st.dataframe(detail.transactions, width="stretch")
                if detail.total:
                    st.caption(detail.total)


def _show_downloads(result: Result, *, round_amount: bool) -> None:
    markdown_data, pdf_data = summary_downloads(result, round_amount=round_amount)
    st.download_button(
        label="ELSTER Summary (Markdown) herunterladen",
        data=markdown_data,
        file_name="tax_summary_elster.md",
        mime="text/markdown",
    )
    st.download_button(
        label="ELSTER Summary (PDF) herunterladen",
        data=pdf_data,
        file_name="tax_summary_elster.pdf",
        mime="application/pdf",
    )


def main() -> None:
    st.set_page_config(page_title="Swissquote Tax Calculator", layout="wide")
    st.title("Swissquote ELSTER Steuer-Auswertung")

    st.sidebar.header("Konfiguration")
    tax_year_input = st.sidebar.number_input(
        "Steuerjahr (optional, 0 = automatisch)", min_value=0, max_value=2030, value=0
    )
    round_amounts = st.sidebar.checkbox("Auf ganze Euro runden", value=True)
    export_summary_checked = st.sidebar.checkbox("ELSTER-Mapping-Datei exportieren", value=True)

    uploaded_file = st.file_uploader("Swissquote CSV-Datei hochladen", type=["csv"])
    if uploaded_file is None:
        st.session_state.pop("calculation", None)
        return

    csv_content = uploaded_file.getvalue()
    tax_year = tax_year_input or None
    inputs = (uploaded_file.name, sha256(csv_content).digest(), tax_year)
    stored_inputs, result = st.session_state.get("calculation", (None, None))
    if stored_inputs != inputs:
        st.session_state.pop("calculation", None)
        result = None

    if st.button("Auswertung starten", type="primary"):
        st.session_state.pop("calculation", None)
        with st.spinner("Verarbeite Transaktionen und rufe EZB-Kurse ab..."):
            try:
                with tempfile.TemporaryDirectory() as directory:
                    csv_path = Path(directory) / "transactions.csv"
                    csv_path.write_bytes(csv_content)
                    result = calculate_taxes(TaxConfig(csv_path, tax_year))
            except ValueError as error:
                st.error(str(error))
                return
        st.session_state.calculation = (inputs, result)

    if result is not None:
        summary = build_results_view(result, round_amount=round_amounts)
        st.success(f"Ergebnisse für Steuerjahr {summary.tax_year}")

        _display_results(summary)

        with st.expander("Transaktionsdetails anzeigen", expanded=False):
            _display_details(build_details_view(result, round_amount=round_amounts))

        if export_summary_checked:
            _show_downloads(result, round_amount=round_amounts)


def run_app() -> None:
    process = subprocess.Popen(["streamlit", "run", __file__])
    try:
        exit_code = process.wait()
        if exit_code:
            raise SystemExit(exit_code)
    except KeyboardInterrupt:
        process.terminate()
        process.wait()


if __name__ == "__main__":
    main()
