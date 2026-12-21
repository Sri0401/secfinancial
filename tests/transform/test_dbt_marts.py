"""Builds the dbt project on a small synthetic universe and checks the standardised metrics.

Each fact below exercises one rule of the concept map or metric_annual; the comments say which.
"""

from __future__ import annotations

from decimal import Decimal

import duckdb
import pytest
from _dbt_sample import dbt_build, land_sample, num_row, sample_files, sub_row

dbt_main = pytest.importorskip("dbt.cli.main", reason="install the 'transform' extra")

FY23 = "0000000001-24-000001"  # ACME's FY2023 10-K
FY22 = "0000000001-23-000001"  # ACME's FY2022 10-K
FY23_AMENDED = "0000000001-24-000002"  # 10-K/A restating ACME's FY2023 revenue
BANK = "0000000002-24-000001"  # a bank: outside the screening universe
RETAILER = "0000000003-24-000001"  # a retailer whose year ends in January
HARDWARE_FY23 = "0000000004-24-000001"  # a computer maker: in the marts, not in the universe
HARDWARE_FY22 = "0000000004-23-000001"

# The screening-universe rules, scaled down to the sample data.
SCOPE_VARS = {
    "scope_first_fiscal_year": 2022,
    "scope_last_fiscal_year": 2023,
    "scope_min_revenue_usd": 500,
}

SUB_ROWS = [
    sub_row(FY23),
    sub_row(FY22, period="20221231", filed="20230215"),
    sub_row(FY23_AMENDED, form="10-K/A", filed="20240401"),
    sub_row(BANK, cik="2", name="FIRST BANK", sic="6022"),
    sub_row(RETAILER, cik="3", name="SPORTS RETAIL", sic="5940", period="20240131",
            filed="20240320"),
    sub_row(HARDWARE_FY23, cik="4", name="COMPUTER MAKER", sic="3571"),
    sub_row(HARDWARE_FY22, cik="4", name="COMPUTER MAKER", sic="3571", period="20221231",
            filed="20230215"),
]  # fmt: skip

NUM_ROWS = [
    # Revenue: `Revenues` outranks the contract-revenue tag; the 10-K/A's restatement wins.
    num_row(FY23, "Revenues", "20231231", 4, "1000"),
    num_row(FY23, "RevenueFromContractWithCustomerExcludingAssessedTax", "20231231", 4, "900"),
    num_row(FY23_AMENDED, "Revenues", "20231231", 4, "1100"),
    # Ignored: a prior-year comparative and a segment breakdown.
    num_row(FY23, "Revenues", "20221231", 4, "999"),
    num_row(FY23, "Revenues", "20231231", 4, "700", segments="ProductOrService=Cloud;"),
    # Gross profit is not tagged, so it is revenue minus cost of revenue: 1100 - 400.
    num_row(FY23, "CostOfRevenue", "20231231", 4, "400"),
    # D&A is not tagged as a total, so it is depreciation plus amortization: 50 + 30.
    num_row(FY23, "OperatingIncomeLoss", "20231231", 4, "200"),
    num_row(FY23, "Depreciation", "20231231", 4, "50"),
    num_row(FY23, "AmortizationOfIntangibleAssets", "20231231", 4, "30"),
    # SEC FSDS reports per-share amounts in plain USD.
    num_row(FY23, "EarningsPerShareDiluted", "20231231", 4, "1.25"),
    # Free cash flow 250 - 50; balances at year end (instants, qtrs 0).
    num_row(FY23, "NetCashProvidedByUsedInOperatingActivities", "20231231", 4, "250"),
    num_row(FY23, "PaymentsToAcquirePropertyPlantAndEquipment", "20231231", 4, "50"),
    num_row(FY23, "Assets", "20231231", 0, "5000"),
    num_row(FY23, "LiabilitiesAndStockholdersEquity", "20231231", 0, "5000"),
    num_row(FY23, "LongTermDebtNoncurrent", "20231231", 0, "600"),
    num_row(FY23, "CashAndCashEquivalentsAtCarryingValue", "20231231", 0, "100"),
    num_row(FY22, "Revenues", "20221231", 4, "800"),
    num_row(BANK, "Revenues", "20231231", 4, "5"),
    num_row(RETAILER, "Revenues", "20240131", 4, "10"),
    num_row(HARDWARE_FY23, "Revenues", "20231231", 4, "2000"),
    num_row(HARDWARE_FY22, "Revenues", "20221231", 4, "2000"),
]


@pytest.fixture(scope="module")
def warehouse(tmp_path_factory: pytest.TempPathFactory) -> duckdb.DuckDBPyConnection:
    data_dir = tmp_path_factory.mktemp("marts")
    land_sample(data_dir, sample_files(SUB_ROWS, NUM_ROWS))
    with pytest.MonkeyPatch.context() as monkeypatch:
        statuses = dbt_build(dbt_main, data_dir, monkeypatch, SCOPE_VARS)
    assert set(statuses.values()) <= {"success", "pass"}, statuses
    return duckdb.connect(str(data_dir / "warehouse" / "deallens.duckdb"))


def test_universe_is_filtered_by_sic_and_uses_sec_fiscal_years(
    warehouse: duckdb.DuckDBPyConnection,
) -> None:
    companies = warehouse.execute(
        "select cik, sector_key, first_fiscal_year, last_fiscal_year "
        "from marts.dim_company order by cik"
    ).fetchall()
    # The bank (SIC 6022) is out of scope; a year ending 2024-01-31 is FY2023.
    assert companies == [
        (1, "application_software", 2022, 2023),
        (3, "specialty_retail", 2023, 2023),
        (4, "industrial_machinery", 2022, 2023),
    ]


def test_revenue_comes_from_the_preferred_tag_in_the_latest_filing(
    warehouse: duckdb.DuckDBPyConnection,
) -> None:
    rows = warehouse.execute(
        "select fiscal_year, value, source_tag, source_form_type, source_accession_number "
        "from marts.fct_financial_facts where cik = 1 and metric_key = 'revenue' "
        "order by fiscal_year"
    ).fetchall()
    assert rows == [
        (2022, Decimal("800"), "Revenues", "10-K", FY22),
        (2023, Decimal("1100"), "Revenues", "10-K/A", FY23_AMENDED),
    ]


def test_metric_annual_derives_ratios_and_growth(warehouse: duckdb.DuckDBPyConnection) -> None:
    cursor = warehouse.execute(
        "select * from marts.metric_annual where cik = 1 and fiscal_year = 2023"
    )
    columns = [d[0] for d in cursor.description]
    row = dict(zip(columns, cursor.fetchone() or (), strict=True))

    assert row["revenue"] == Decimal("1100")
    assert row["gross_profit"] == Decimal("700")
    assert row["is_gross_profit_derived"] is True
    assert row["depreciation_and_amortization"] == Decimal("80")
    assert row["is_da_derived"] is True
    assert row["eps_diluted"] == Decimal("1.25")
    assert row["ebitda"] == Decimal("280")
    assert row["free_cash_flow"] == Decimal("200")
    assert row["total_debt"] == Decimal("600")
    assert row["net_debt"] == Decimal("500")
    assert row["gross_margin"] == pytest.approx(700 / 1100)
    assert row["net_debt_to_ebitda"] == pytest.approx(500 / 280)
    assert row["revenue_growth_yoy"] == pytest.approx(1100 / 800 - 1)
    # Three years of history are not there, so no CAGR rather than one over a shorter span.
    assert row["revenue_cagr_3y"] is None


def test_screening_universe_and_the_filings_to_download(
    warehouse: duckdb.DuckDBPyConnection,
) -> None:
    # The retailer is too small and has one year only; the computer maker's SIC is excluded.
    universe = warehouse.execute("select cik, latest_revenue from marts.screening_universe")
    assert universe.fetchall() == [(1, Decimal("1100"))]

    filings = warehouse.execute(
        "select fiscal_year, accession_number from marts.screening_filings order by fiscal_year"
    )
    # FY2023 is the original 10-K, not the 10-K/A that restated its revenue.
    assert filings.fetchall() == [(2022, FY22), (2023, FY23)]
