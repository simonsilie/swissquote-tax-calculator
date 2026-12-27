# Calculation reference

## Amount precision and rounding

CSV amounts and rates use 12 decimal places. For income totals and the net totals of separate tax bookings, transactions at the same rate are summed in the booking currency. The converted subtotals are combined as exact fractions that retain repeating digits until display rounding. Transaction tables show individual EUR conversions with 12 decimal places.

Withholding tax summaries use the original booking amounts and each booking's exchange rate. For each dividend or interest payment with foreign withholding, the credit is the smaller of the tax withheld and the gross income multiplied by that payment's `max_creditable_rate`, calculated in the booking currency. The credit and excess are converted to EUR as exact fractions. The overall totals, country breakdown, Swiss refundable excess, domestic tax and its components, and unclassified tax amounts retain that precision until display rounding. Transaction-level tax columns use fixed-precision EUR amounts.

FIFO rounds EUR proceeds and cost allocations to cents using `ROUND_HALF_UP` and retains those cents through aggregation. The CLI, Streamlit, and ELSTER report use half-even rounding for display, to cents by default or to whole euros when selected. At 1.20 USD per EUR, 0.60 USD converts to €0.50 and rounds to €0 whether booked once or in three payments of 0.20 USD.

## Withholding tax rules

The Swissquote export column `Kosten` can contain foreign withholding tax, German capital gains tax, or other charges. Amounts in this column remain unclassified without a matching rule, including for German ISINs.

The application automatically loads `withholding-tax-rules.toml` from the working directory. Start with the [template](../withholding-tax-rules.template.toml).

- `[[country]]` matches the first two characters of an ISIN. A `[[security]]` rule for a specific ISIN takes precedence. Use specific rules for ETFs, internationally assigned ISINs such as `XS…`, and securities whose tax treatment differs from the prefix rule.
- Set the source country, tax treatment, and creditable rate. For `domestic`, set `max_creditable_rate = 0.0`. For `foreign`, the application caps the credit at gross income multiplied by `max_creditable_rate`. The report lists excess foreign tax and unclassified amounts separately. Check the rule values against the tax certificate and the applicable tax treaty.
- `instrument` defaults to `"share"` and routes dividends to Anlage KAP. Set `instrument = "fund"` for fund or ETF distributions reported in Anlage KAP-INV. If `fund_type` is missing, the report shows the gross distribution as an unresolved fund type, with no form line or partial exemption.

### Tax bookings and gross income

Separate tax bookings are classified as well. German domestic deductions are split proportionally between capital gains tax and the solidarity surcharge. This split assumes the deduction excludes church tax. Refunds reduce domestic deductions. An unambiguously matched full reversal cancels the deduction in the booking currency, even when it appears in `Kosten` and the exchange rates differ between the bookings.

A separate domestic tax booking is assigned to a dividend of the same ISIN on the same day if the match is unique. If the ISIN has only one dividend in the tax year, the booking dates may differ. Ambiguous dividends are reported without a form line. Foreign tax bookings without associated gross income remain unresolved.

The application adds withholding tax from `Kosten` to dividend and interest net amounts when a rule classifies the amount as domestic or foreign tax. It converts the net amount and the recognized deduction at the same rate. For an unclassified charge, the report uses the net income amount and flags the charge for review. Deductions recorded as negative values in the CSV are shown as positive amounts.

## Stock sales

The application trims whitespace and uppercases ISINs before applying tax rules and matching sales to purchases using FIFO. Realized gain or loss is net sale proceeds in EUR less the matched acquisition costs in EUR. The CSV field `Nettobetrag` includes purchase and sale charges. With a multi-year export, only income and sales for the selected tax year are reported, while earlier purchases supply the acquisition costs.

For stock sales without German withholding, the ELSTER report includes the net result in capital income without domestic withholding and lists stock gains and losses separately. A CSV with no sale transactions produces no stock-sale entry.

## Anlage KAP line mapping

The CLI, Streamlit app and ELSTER report show one total per form line. Line 7 combines dividends and interest subject to domestic withholding. The CLI and app show the components separately below the form totals.

| Report entry | 2025 | 2026 |
| --- | ---: | ---: |
| Income with domestic withholding | 7 | 7 |
| Domestic dividends without domestic withholding | 18 | 15 |
| Foreign capital income, including foreign dividends and the net stock-sale result | 19 | 16 |
| Stock gains included in foreign capital income | 20 | 17 |
| Stock losses | 23 | 19 |
| Creditable German capital gains tax | 37 | 39 |
| Creditable solidarity surcharge | 38 | 40 |
| Creditable foreign tax on dividends and interest | 41 | 43 |

For other years, the application reports amounts without form line numbers. Check the final credit and line assignments against the form for the tax year.

## CSV validation

Without `--tax-year`, all transactions must fall in the same year. With it, the application checks all dates and validates amounts, quantities, and currencies for the selected year and earlier years. Amounts and quantities must be finite. The application reports invalid values with their CSV line numbers. Required fields must be present, every currency needs a rate, and sales require an ISIN, a quantity, and enough matched shares.

## Exchange rates

The application uses the rate for the transaction date and caches daily rates. API failures, invalid rates, and cache errors stop the calculation. Offline mode uses the approximate annual rates below and stops if a required rate is unavailable.

| Year | USD per EUR | CHF per EUR |
| --- | ---: | ---: |
| 2025 | 1.05 | 0.93 |
| 2024 | 1.0825 | 0.9525 |
| 2023 | 1.0812 | 0.9718 |
| 2022 | 1.0534 | 1.0048 |
| 2021 | 1.1829 | 1.0811 |
| 2020 | 1.1421 | 1.0706 |

## PDF export

WeasyPrint requires Pango for PDF export.

| Platform | Command |
| --- | --- |
| macOS | `brew install pango` |
| Ubuntu / Debian | `sudo apt install libpango-1.0-0` |
| Fedora / RHEL | `sudo dnf install pango` |
| Arch Linux | `sudo pacman -S pango` |
