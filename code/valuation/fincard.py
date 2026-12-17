#!/usr/bin/env python3
"""
Financial card — codified digits-by-date for any ticker. PURE CODE, zero models.

WHY (David, 2026-08-12): every number a decision uses comes from code, dated and
sourced, never from a model's working memory. Both arithmetic incidents happened
in hand-derivation (TRIP's $824M net-cash error, LYFT's CFO-mislabeled-as-FCF).
Deep-numbers doctrine (same day): as many first-hand figures as possible on the
card, full period series retained, so any complicated figure is ONE CODED
EXPRESSION away (see query.py) — the PM writes code, never raw arithmetic.

fincard.json:
  figures   headline value per concept, duration-checked. TTM built from 4
            verified contiguous quarters — including quarters DERIVED by
            YTD-differencing (10-Q cash-flow statements report YTD; Q_n =
            YTD_n - YTD_{n-1}, flagged "derived") — else honestly-labeled FY.
            Every figure: value, unit, period|asof, tag, form, filed.
  series    per-concept history (last 12 quarters + 8 fiscal years) so trends
            and custom aggregates are computable without re-fetching EDGAR.
  derived   net cash, EV, FCF, margins, returns, leverage, dilution, yields —
            every value ships WITH its formula and inputs inline.
  valuation MECHANICAL ruler: reverse-DCF implied growth + DCF/share grid at
            fixed assumptions (10y, the 9% house WACC, 2.5% terminal) on UNLEVERED
            FCF, net debt subtracted once (2026-09-22; `ruler` carries the inputs —
            see THE MECHANICAL RULER below). Never a thesis.
  cross_checks  computed market cap vs Finnhub's (catches share-class/unit
            errors — multi-class issuers under-report dei shares); flagged >10%.
  flags     everything missing, mixed-period, or upper-bound — part of the number.

Used by BOTH books: agent dossiers (dossier.py -> names/<TK>/fincard.json) and
research-book evidence packs (evidence.py -> _evidence/fincard.json).
CLI: fincard.py TICKER [--cik N] [--out FILE]
"""
import datetime as dt
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

ENGINE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from edgar_identity import UA  # SEC contact identity, config-driven
import secdoor  # the box's one SEC door, with _get's own fetch as fallback

# concepts measured over a period; unit defaults to USD unless noted
FLOW = {
    "revenue": ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet"],
    # CostDirectMaterial last: RRGB (Red Robin, a restaurant operator) breaks its
    # "Restaurant operating costs" block into Cost of sales / Labor / Other operating
    # rather than one COGS line, and tags Cost of sales with this concept —
    # $150,686,000 for the 28wk YTD to 2026-07-12, consistent with a ~22% food-cost
    # ratio and continuous with FY2021-FY2025 annual filings (2026-08-20).
    "cogs": ["CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfServices",
             "CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization",
             "CostDirectMaterial"],
    "gross_profit": ["GrossProfit"],
    "rnd": ["ResearchAndDevelopmentExpense"],
    "sga": ["SellingGeneralAndAdministrativeExpense",
            "GeneralAndAdministrativeExpense"],
    "op_income": ["OperatingIncomeLoss"],
    # NOT read into op_income directly (CostsAndExpenses is a subtotal, not equivalent
    # in every issuer's statement layout) — used only as the op_income_calc fallback
    # below, for issuers whose income statement goes straight from this subtotal to
    # Other Income/Expense with no OperatingIncomeLoss line at all (CXW post its 2021
    # REIT->C-corp conversion: Revenue -> Costs and Expenses, Total -> Other Income/
    # Expense -> pretax income, confirmed against the statement face, 2026-08-18).
    "costs_and_expenses": ["CostsAndExpenses"],
    # InterestAndDebtExpense last: it is the same "cost of borrowing" line under a
    # different name (ETD prints "Interest and other financing costs" and tags it that
    # way; InterestExpense died at 2024-06-30 and the card flagged a retired tag).
    # NEVER add InterestIncomeExpenseNonoperatingNet / InterestIncomeExpenseNet here —
    # those are NET of interest income and carry the OPPOSITE sign (NCLH -336.9M,
    # SYY -512M); they would invert interest_coverage.
    # InterestExpenseBorrowings: WELL (a REIT) switched to this tag at 2026-03-31
    # ($192.715M) from InterestExpenseDebt (last point 2024-09-30, $419.79M for 9mo) —
    # same "cost of borrowing" line, continuous magnitude across the switch (2026-08-18).
    "interest_expense": ["InterestExpense", "InterestExpenseDebt",
                         "InterestExpenseNonoperating", "InterestExpenseOperating",
                         "InterestAndDebtExpense", "InterestExpenseBorrowings"],
    "pretax_income": ["IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
                      "IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments"],
    "tax": ["IncomeTaxExpenseBenefit"],
    # ProfitLoss LAST and only as a fallback: it INCLUDES noncontrolling interests
    # where NetIncomeLoss is parent-only — same precedence rule already used for
    # equity below. Issuers switch tags mid-life (ETD's NetIncomeLoss stops at
    # 2025-03-31; its 10-Q "Net income" 28,129 for the FY26 nine months is tagged
    # ProfitLoss, and ETD has no NCI so the two are identical). rows_for picks the
    # freshest tag, so where an issuer files both the parent-only tag still wins.
    "net_income": ["NetIncomeLoss", "ProfitLoss"],
    "eps_diluted": ["EarningsPerShareDiluted"],                     # USD/shares
    "shares_diluted_wavg": ["WeightedAverageNumberOfDilutedSharesOutstanding"],  # shares
    "cfo": ["NetCashProvidedByUsedInOperatingActivities",
            "NetCashProvidedByUsedInOperatingActivitiesContinuingOperations"],
    # PaymentsForProceedsFromProductiveAssets: RYAM's successor to PaymentsToAcquire-
    # PropertyPlantAndEquipment (died 2021-12-31) — same cash-capex line, continuous
    # magnitude (~$95-116M/yr both sides of the switch, 2026-08-18).
    # PaymentsToAcquireOtherPropertyPlantAndEquipment: EE (Excelerate Energy, an LNG
    # company) tags its Cash Flow Statement "Purchases of property and equipment" line
    # with this concept instead of the plain PaymentsToAcquirePropertyPlantAndEquipment
    # tag — $283.833M at 2026-06-30 (6mo YTD, 10-Q filed 2026-08-06), consistent with
    # PP&E net growing ~$225M over the same half (2026-08-20).
    # PaymentsToAcquireOilAndGasPropertyAndEquipment: the oil & gas sector's own capex
    # line (GTE/Gran Tierra Energy tags "Additions to oil and gas properties" this way,
    # quality.py-open fincard-flag:GTE:capex, 2026-08-28) — same cash-outflow role as
    # PaymentsToAcquirePropertyPlantAndEquipment, sector-specific caption.
    # PaymentsToExploreAndDevelopOilAndGasProperties: TXO Partners' E&P-stage capex
    # line ($24.67M H1-2026 alone) — the same sector role as PaymentsToAcquireOilAnd-
    # GasPropertyAndEquipment above, an exploration/development-phase naming variant.
    # Checked for the MYGN/KNX collision shape (below) before adding: neither TXO nor
    # TALO (also resolved by this tag) carries any other capex-like concept at all, so
    # there is no coexisting bigger line this could be masking.
    #
    # PaymentsToAcquireOtherProductiveAssets and PaymentsToAcquireMachineryAndEquipment
    # were BOTH tried and REVERTED here (2026-09-01, corpus-wide rebuild review): each
    # fixed MYGN/KNX/HUT/MDXG cleanly but MACHINERYANDEQUIPMENT also silently promoted
    # NUVB's small $27K-354K/yr lab-equipment line over its OWN already-correctly-
    # resolved PaymentsForCapitalImprovements ($8,000,000 FY2025) — both tags are
    # genuinely, simultaneously reported by NUVB for the SAME periods in the SAME
    # filings, so "most recent wins" cannot tell them apart. A tag name that is one
    # issuer's WHOLE capex line and another issuer's minor side-line is a DEFINITION
    # collision, not a naming one (same lesson as the RESCUE table's total_liabilities
    # disaster above) — safe only case-by-case. See MANUAL below for KNX/HUT/MDXG
    # instead of a blanket tag-map addition.
    "capex": ["PaymentsToAcquirePropertyPlantAndEquipment", "PaymentsToAcquirePropertyAndEquipment",
              "PaymentsToAcquireProductiveAssets", "PaymentsForCapitalImprovements",
              "PaymentsToDevelopRealEstateAssets", "PaymentsForProceedsFromProductiveAssets",
              "PaymentsToAcquireOtherPropertyPlantAndEquipment",
              "PaymentsToAcquireOilAndGasPropertyAndEquipment",
              "PaymentsToExploreAndDevelopOilAndGasProperties"],
    # SEPARATE cash-flow line from "capex" above, not an alternate tag for it — capitalized
    # software development is its own investing-activities caption, landing on the balance
    # sheet as an intangible, never PP&E. Software-heavy issuers routinely tag BOTH lines
    # (fincard.py-033, PM 2026-08-21): TLS tags PP&E additions AND PaymentsToDevelopSoftware
    # separately in the same 10-Q, and the issuer's OWN "Free Cash Flow" press-release figure
    # only reconciles once both are subtracted from CFO — a card that kept PP&E-only capex
    # read 17.99% FCF margin against TLS's reported 13.9%. Combined additively with "capex"
    # in the fcf build below (see the capex_sw handling there), never treated as an alternate
    # tag NAME for the same line the way FLOW_MERGE gap-fills capex's own PP&E alternates.
    "capex_software": ["PaymentsToDevelopSoftware", "CapitalizedComputerSoftwareAdditions"],
    # CostDepreciationAmortizationAndDepletion (MTX) and CostOfGoodsAndServicesSold-
    # DepreciationAndAmortization (PEG, a regulated utility's "Cost, Depreciation and
    # Amortization" line) are the same D&A figure filed under a cost-statement caption
    # instead of a standalone D&A line; Depreciation LAST and only once amortization has
    # gone to zero (FTK fully wrote off goodwill/intangibles by 2021 — nothing left to
    # amortize, so the company now tags pure depreciation and that alone equals D&A for
    # this issuer). Measured 2026-08-18.
    "dna": ["DepreciationDepletionAndAmortization", "DepreciationAndAmortization",
            "DepreciationAmortizationAndAccretionNet",
            "CostDepreciationAmortizationAndDepletion",
            "CostOfGoodsAndServicesSoldDepreciationAndAmortization", "Depreciation"],
    # AllocatedShareBasedCompensationExpense is the income-statement total for the same
    # expense the cash-flow add-back reports; issuers that stop tagging the add-back keep
    # tagging this one (ARES 386.4M, DAN 19M, FLEX 51M all current at 2026-06 while
    # ShareBasedCompensation sat at 2011-2014 values and read as a retired tag).
    # AdjustmentsToAdditionalPaidInCapitalSharebasedCompensationRequisiteServicePeriod-
    # RecognitionValue last: ALGT tags SBC only in its equity-roll-forward statement
    # ("Share-based compensation" line, $13.529M at 2026-06-30) once it stopped tagging
    # ShareBasedCompensation quarterly after 2019-Q3 (2026-08-18).
    "sbc": ["ShareBasedCompensation", "AllocatedShareBasedCompensationExpense",
            "AdjustmentsToAdditionalPaidInCapitalSharebasedCompensationRequisiteServicePeriodRecognitionValue"],
    "buybacks": ["PaymentsForRepurchaseOfCommonStock"],
    "dividends_paid": ["PaymentsOfDividendsCommonStock", "PaymentsOfDividends"],
    "acquisitions": ["PaymentsToAcquireBusinessesNetOfCashAcquired"],
    # BANK/THRIFT REVENUE BASIS inputs (fincard.py-072, PM decision 2026-08-28): a
    # depository tags NO Revenues/RevenueFromContractWithCustomer* concept — banks
    # don't recognize interest income under ASC 606. These three feed the bank-basis
    # revenue fallback below (net interest income + noninterest income, or gross
    # interest income - interest expense + noninterest income); AUX_ONLY — never a
    # standalone "revenue" concept themselves.
    "bank_net_interest_income": ["InterestIncomeExpenseNet"],
    "bank_interest_income_gross": ["InterestAndDividendIncomeOperating"],
    "bank_noninterest_income": ["NoninterestIncome"],
}
FLOW_UNITS = {"eps_diluted": "USD/shares", "shares_diluted_wavg": "shares"}
# STOCK measures reported per period (a weighted-average count) — never additive.
# TTM is the AVERAGE of its periods, and a quarter may NOT be derived by
# YTD-differencing: Q4 = FY_wavg - 9M_wavg is arithmetic nonsense (it printed ARI
# 410,541,977 diluted shares against 128.2M actual — BOOK.md fincard defect (c),
# 2026-08-13). Summing 4x'd every per-share denominator built off the card.
FLOW_AVG = {"shares_diluted_wavg"}
# eps_diluted is a per-share RATIO, not an additive dollar amount — GAAP gives no
# guarantee that YTD_9mo_eps - YTD_6mo_eps reproduces the true Q3 EPS (the diluted
# share count folded into the ratio differs period to period), and subtracting two
# nearly-equal cumulative EPS figures amplifies float noise into nonsense: GOGO's
# ytd-diff derived Q4 read eps_diluted -1.04e-17, JOB's -8.67e-18 (fincard.py-080).
# Never derived by YTD-differencing — only direct quarter/FY facts are used, same
# treatment as the FLOW_AVG stock measure.
FLOW_NO_YTD_DIFF = FLOW_AVG | {"eps_diluted"}
# concepts whose alternate tags are the SAME reported line under different tag
# names, so rows may be MERGED across tags to fill period gaps (the freshest tag
# still wins any period it reports). capex only: issuers split one "purchases of
# property and equipment" line across tags by form type — SONO tags its 10-Qs
# PaymentsToAcquirePropertyPlantAndEquipment and its 10-Ks PaymentsToAcquire-
# ProductiveAssets, so no TTM ever assembled and a FY2023 figure was served as
# current for 1001 days (2026-08-14). NEVER merge concepts whose alternates differ
# in DEFINITION (sga: SG&A vs G&A; dividends_paid: common-only vs total).
FLOW_MERGE = {"capex", "capex_software"}
# balance-sheet points in time
INSTANT = {
    # the RESTRICTED-inclusive tag stays LAST, and the two narrower balance-sheet tags
    # come first, because rows_for breaks ties on first-listed: QVCG (in Chapter 11) tags
    # its balance-sheet "Cash and cash equivalents" 1,019M as CashEquivalentsAtCarryingValue
    # and its restricted 493M separately, so the combined tag served 1,512M as "cash" into
    # net cash and EV — $493M of restricted money the company cannot spend (2026-08-18).
    # PFGC's balance sheet line is captioned and tagged plain "Cash" (92.4M at 2026-06-27)
    # while CashCashEquivalentsRestricted... died in 2019 and read as a retired tag.
    "cash": ["CashAndCashEquivalentsAtCarryingValue", "Cash", "CashEquivalentsAtCarryingValue",
             "CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents"],
    # AFS alternates come LAST on purpose: rows_for breaks ties on first-listed, and
    # AvailableForSaleSecuritiesDebtSecurities is the TOTAL AFS portfolio (current +
    # noncurrent + restricted). It is the right answer only where the issuer has no
    # cleaner tag — KLAC classifies its whole $3.21B portfolio as current and tags
    # nothing else, so st_investments sat at a 2018 value and net cash understated by
    # $3.2B (2026-08-15). Where a precise tag exists it must win: LYFT tags
    # ShortTermInvestments 657M and AFS-total 1,962M on the SAME date, and the extra
    # 1.3B is RESTRICTED investments backing insurance reserves — never net-cash money.
    # DebtSecuritiesAvailableForSaleExcludingAccruedInterest* are the post-ASU-2016-13
    # renames of the AvailableForSaleSecuritiesDebtSecurities* tags — the SAME line, and
    # issuers migrate without warning (XYZ's "Investments in short-term debt securities"
    # 310,845K at 2026-06-30 is tagged the new way while the old tag stopped in 2023-06,
    # so st_investments read STALE and net cash lost $311M — 2026-08-18). Precise
    # current/noncurrent tags stay ahead of the AFS TOTAL fallback for the KLAC/LYFT
    # reason above.
    # TradingSecurities/MarketableSecurities (no Current/Noncurrent qualifier) added
    # LAST, same reasoning as the AFS-total fallback above — MATW retired
    # ShortTermInvestments in 2011 (STALE 5387d, quality.py fincard-flag:MATW:
    # st_investments, numbers 2026-09-19) and moved to TradingSecurities, which is
    # current-only for MATW (confirmed: both read $0 at 2026-06-30, same period) but an
    # unqualified tag is a TOTAL on some issuers, so it stays behind every current-
    # qualified alternate.
    "st_investments": ["ShortTermInvestments", "MarketableSecuritiesCurrent",
                       "AvailableForSaleSecuritiesDebtSecuritiesCurrent",
                       "DebtSecuritiesAvailableForSaleExcludingAccruedInterestCurrent",
                       "AvailableForSaleSecuritiesDebtSecurities",
                       "TradingSecurities", "MarketableSecurities"],
    "lt_investments": ["LongTermInvestments", "MarketableSecuritiesNoncurrent",
                       "AvailableForSaleSecuritiesDebtSecuritiesNoncurrent",
                       "DebtSecuritiesAvailableForSaleExcludingAccruedInterestNoncurrent"],
    # NET-CASH EXTRAS (memo fincard-net-cash-misses-deposits, CLBT 2026-12-16): net_cash was
    # cash + st_investments only, and CLBT's 20-F carries 161,049K of short-term bank deposits
    # (tagged DepositsAssetsCurrent) and 97,959K of non-current marketable securities beside
    # them — card 269.1M vs a filed ~535.0M at 2025-12-31. lt_investments cannot be reused:
    # LongTermInvestments (its first alternate) is often an equity-method or strategic stake.
    # Only the marketable/AFS non-current tags count. DepositsAssetsCurrent is by its us-gaap
    # definition a SECURITY deposit; it counts only with evidence it is bank money (see
    # _net_cash_extras). The non-current DepositsAssets tag is not mapped: in practice it is
    # lease and utility deposits.
    "lt_securities": ["MarketableSecuritiesNoncurrent",
                      "AvailableForSaleSecuritiesDebtSecuritiesNoncurrent",
                      "DebtSecuritiesAvailableForSaleExcludingAccruedInterestNoncurrent"],
    "deposits": ["DepositsAssetsCurrent"],
    # SYY captions the line "Accounts receivable, less allowances" (5,755M at 2026-03-28)
    # and tags it AccountsNotesAndLoansReceivableNetCurrent; ReceivablesNetCurrent last
    # filed in 2011 and read as a retired tag.
    # AccountsAndOtherReceivablesNetCurrent last: OLN and VHI both merged AR into a
    # combined "accounts and other receivables" line (OLN $988.6M at 2026-06-30, VHI
    # $434.2M at 2026-06-30) after their split AR/other tags went stale (2026-08-18).
    "receivables": ["AccountsReceivableNetCurrent", "ReceivablesNetCurrent",
                    "AccountsNotesAndLoansReceivableNetCurrent",
                    "AccountsAndOtherReceivablesNetCurrent"],
    # SYY tags its single "Inventories" line (5,291M at 2026-03-28) with the finished-goods
    # tag; InventoryNet stops in 2011. Listed after InventoryNet so an issuer filing both
    # the total and the component keeps the TOTAL.
    # InventoryRawMaterialsAndSupplies last: PEG (a regulated utility) has no finished-
    # goods inventory — its balance-sheet "Materials and supplies" line is the utility
    # equivalent (fuel/spare-parts stock), $868M at 2026-06-30 (2026-08-18).
    "inventory": ["InventoryNet", "InventoryFinishedGoodsNetOfReserves",
                 "InventoryRawMaterialsAndSupplies"],
    "current_assets": ["AssetsCurrent"],
    # PublicUtilitiesPropertyPlantAndEquipmentNet last: PEG's balance sheet has never
    # used the generic industrial PP&E tag — it captions the line "Property, plant and
    # equipment, net" but tags it with the utility-specific concept, $42.931B at
    # 2026-06-30 (2026-08-18).
    "ppe_net": ["PropertyPlantAndEquipmentNet",
                "PropertyPlantAndEquipmentAndFinanceLeaseRightOfUseAssetAfterAccumulatedDepreciationAndAmortization",
                "PublicUtilitiesPropertyPlantAndEquipmentNet"],
    "goodwill": ["Goodwill"],
    "intangibles": ["FiniteLivedIntangibleAssetsNet", "IntangibleAssetsNetExcludingGoodwill"],
    "total_assets": ["Assets"],
    "current_liabilities": ["LiabilitiesCurrent"],
    # LongTermLineOfCredit last: a drawn revolver IS balance-sheet debt, and a name that
    # has only ever borrowed on its revolver tags nothing else — YELP drew $100M in
    # Q2-2026 while the card's freshest debt tag was a 2016 term loan, so net cash
    # overstated by $100M and the card called itself UNRELIABLE for the wrong reason
    # (2026-08-15). Listed after the totals so an issuer that tags both (ICLR: both
    # 2,111M on 2026-06-30) keeps the TOTAL, never the revolver component alone.
    # OtherLongTermDebt{Noncurrent,Current} last: they are "other" components by
    # definition, but an issuer with one debt caption may tag the WHOLE line that way —
    # XYZ's balance sheet prints "Current portion of long-term debt 0" and "Long-term debt
    # 5,720,569" at 2026-06-30 tagged exactly so, while LongTermDebtCurrent stopped in
    # 2022 and left the card shouting NET CASH UNRELIABLE over a $460M ghost (2026-08-18).
    # Totals stay first so an issuer filing both keeps the total, never the component.
    # FinanceLeaseLiability{Noncurrent,Current} last: a standard us-gaap tag for finance-
    # lease debt, previously absent from this map entirely — TLS (HELD) tags ONLY its
    # finance leases (2,113,000 current + 4,536,000 noncurrent at 2026-06-30) with no other
    # debt concept, so the gap was invisible on the card and then laundered into
    # "PROVEN ZERO" by _zero_proof, since the finance leases sit inside total_liabilities
    # and the balance sheet foots without them (fincard.py-022, 2026-08-20).
    # LongTermNotesPayable / ConvertibleDebtNoncurrent / NotesPayableCurrent /
    # NotesPayableToBankCurrent added 2026-08-25 (quality.py-043, Class B NET CASH
    # UNRELIABLE sweep) — all four verified against the issuer's own footing balance sheet
    # at its 2026-06-30 date before adopting (assets - equity = stated liabilities, exact,
    # in every case): SMID tags its only debt as LongTermNotesPayable 3,475,000 (noncurrent)
    # + NotesPayableCurrent 661,000 (current), reported every quarter with a consistent
    # paydown trend — the prior debt_lt/debt_current tags (FinanceLeaseLiability*) went
    # stale in 2021 when SMID retired its lease and switched to this note. LAB's only debt is
    # ConvertibleDebtNoncurrent 299,000, the same dollar figure the retired LongTermDebt tag
    # last carried at 2024-12-31 — a straight retag, not a new liability. CRTO tags
    # NotesPayableCurrent 5,688,000 (current only; no noncurrent debt reported since 2020,
    # left as debt_lt UNKNOWN rather than guessed zero). BDSX tags NotesPayableToBankCurrent
    # 0 at 2026-06-30, corroborated by its own maturity schedule showing the entire $50M term
    # loan due in year two — a verified zero, not an absent tag.
    # UnsecuredLongTermDebt / LinesOfCreditCurrent added 2026-08-25 (quality.py-043): CDNS
    # (Cadence Design Systems) ties UnsecuredLongTermDebt 2,481,170,000 exactly to
    # DebtInstrumentFaceAmount 2,500,000,000 - unamortized discount/issuance-costs 18,830,000
    # at 2026-03-31 (debt_lt was reading nothing at all — no prior alternate matched); its
    # newly-drawn revolver is tagged LinesOfCreditCurrent 425,000,000 at the same date
    # (zero the three prior quarters, then drawn — genuinely current, not a stale figure).
    # ICLR ties the same LinesOfCreditCurrent tag (1,279,762,000 at 2026-06-30) to the
    # issuer's own combined DebtInstrumentCarryingAmount to the dollar once summed with its
    # already-correct debt_lt and unamortized discount. DebtLongtermAndShorttermCombinedAmount
    # added 2026-09-05 (quality.py fincheck-mismatch:MRP:debt_lt): MRP's single balance-sheet
    # line "Debt obligations, net" (no current/noncurrent split at all) ties to this tag
    # exactly — 2,478,732,000 at 2026-06-30, 2,112,062,000 at 2025-12-31, matching the 10-Q's
    # two printed columns to the dollar. The card had been falling back to NotesPayable
    # (13,000,000, flat every quarter since 2025-Q1 — a separate, immaterial note, not the
    # main debt facility), understating debt_lt by ~99.5%. NotesPayable last, LOWEST priority
    # (only wins when nothing else reports fresher): PRI's entire disclosed debt is
    # NotesPayable 595,716,000 at 2026-06-30 — the prior debt_lt pick was a stale/trivial
    # FinanceLeaseLiability figure understating real debt by ~$595M. NotesPayable is
    # normally a Note-level combined figure (see RESCUE_VETO caution elsewhere in this
    # file) so it is intentionally ordered last — it only replaces a tag that is itself
    # stale or absent, never a fresher, cleaner current/noncurrent split.
    # ConvertibleLongTermNotesPayable added 2026-09-26 (numbers, quality.py fincard-flag:WIX:
    # NET CASH UNRELIABLE): WIX carries its whole debt stack as convertible notes tagged
    # 1,125,769,000 at 2025-12-31 under this concept, which no alternate matched — debt_lt
    # fell back to a 2019 LongTermLoansPayable of 1,219,000, excluded as STALE, and net cash
    # read ~$1.13B too high. The concept INCLUDES the current portion (us-gaap definition),
    # so it is last in line and its current twin is deliberately NOT mapped into
    # debt_current: it only wins where nothing cleaner reports as fresh.
    "debt_lt": ["LongTermDebtNoncurrent", "LongTermDebt", "LongTermLoansPayable",
                "LongTermDebtAndCapitalLeaseObligations", "LongTermLineOfCredit",
                "OtherLongTermDebtNoncurrent", "FinanceLeaseLiabilityNoncurrent",
                "FinanceLeaseLiability", "LongTermNotesPayable", "ConvertibleDebtNoncurrent",
                "UnsecuredLongTermDebt", "DebtLongtermAndShorttermCombinedAmount",
                "NotesPayable", "ConvertibleLongTermNotesPayable"],
    "debt_current": ["LongTermDebtCurrent", "DebtCurrent", "ShortTermBorrowings",
                     "LongTermDebtAndCapitalLeaseObligationsCurrent",
                     "OtherLongTermDebtCurrent", "FinanceLeaseLiabilityCurrent",
                     "NotesPayableCurrent", "NotesPayableToBankCurrent", "LinesOfCreditCurrent",
                     # ENTX (numbers, 2026-09-19, quality.py fincard-flag:ENTX:debt_current):
                     # OtherNotesPayableCurrent=408,000 at 2026-06-30 was an unmapped debt-like
                     # hit leaving debt_current UNKNOWN — the sibling of the already-trusted
                     # NotesPayableCurrent tag, LOWEST priority since it is the "other" bucket.
                     "OtherNotesPayableCurrent"],
    "operating_lease_liab": ["OperatingLeaseLiability"],
    "total_liabilities": ["Liabilities"],
    # PartnersCapital{,IncludingPortionAttributableToNoncontrollingInterest} last: an LP
    # (GEL — Genesis Energy LP) has no "stockholders'" equity at all, corporate-only
    # StockholdersEquity tags stopped in 2015, and the parent-only PartnersCapital tag
    # is ALSO stale (2015) while the NCI-inclusive one is current ($127.68M at
    # 2026-06-30) — same parent-vs-NCI precedence as the StockholdersEquity pair above,
    # just for the partnership form (2026-08-18).
    # MembersEquity last: a cooperative/LLC has no "stockholders'" or "partners'" equity
    # at all — GGROU (Golden Growers Cooperative) tags its balance sheet's "Total
    # members' equity" line this way, $15,865,000 at 2026-06-30, ties to the penny
    # against Assets - Liabilities (2026-08-20). Same precedence idea as PartnersCapital
    # above: a different legal form's equivalent concept, not a subset of equity.
    "equity": ["StockholdersEquity",
               "StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
               "PartnersCapital", "PartnersCapitalIncludingPortionAttributableToNoncontrollingInterest",
               "MembersEquity"],
    # CASH CLAIM check (fincard.py-162): an accrued dividend now payable is a dated
    # claim on cash the balance sheet hasn't paid out yet. CurrentAndNoncurrent first —
    # ARI tags its combined common+preferred accrual this way (492,416,000 at
    # 2026-06-30, the $3.75/sh common dividend "payable July 15, 2026 to stockholders
    # of record as of June 30, 2026" plus preferred); the split current/noncurrent tags
    # are the more common alternates for issuers that don't report a combined total.
    "dividends_payable": ["DividendsPayableCurrentAndNoncurrent", "DividendsPayable",
                          "DividendsPayableCurrent", "DividendsPayableAmount"],
}
# totals some issuers tag only ANNUALLY while tagging the current/noncurrent split
# every quarter — the total then looks like a retired tag (SONO OperatingLease-
# Liability: 10-K-only, "STALE 273d"; DXC/RIG debt sat behind the same pattern).
# Used only when every component is present at the SAME date AND that date beats
# the single-tag pick. Sum of components, never a partial sum.
INSTANT_SUM = {
    "operating_lease_liab": ["OperatingLeaseLiabilityCurrent",
                             "OperatingLeaseLiabilityNoncurrent"],
    # LW (Lamb Weston): the consolidated `Liabilities` tag stopped 2016-11-27 (STALE, 3472d,
    # quality.py-043 2026-08-25) while LiabilitiesCurrent and LiabilitiesNoncurrent both
    # report every quarter (1,415.5M + 4,139.7M = 5,555.2M at 2026-05-31, 10-K) — the two
    # components an issuer keeps tagging quarterly even after retiring the combined total,
    # same shape as operating_lease_liab above.
    "total_liabilities": ["LiabilitiesCurrent", "LiabilitiesNoncurrent"],
}
# total_liabilities's component-sum is NOT safe as a blanket rule the way operating_lease_
# liab's is (that one is a single concept split current/noncurrent by definition, so the
# two halves always foot to the whole). `Liabilities` decomposing into exactly
# `LiabilitiesCurrent + LiabilitiesNoncurrent` is a coincidence of how LW's balance sheet
# is laid out, not a guarantee of the taxonomy. Shipped unscoped in the first cut of
# quality.py-043 (2026-08-25) and caught by the blast-radius sweep (2026-08-26): a
# rate-regulated utility balance sheet keeps major captions (long-term debt, regulatory
# liabilities, deferred taxes) OUTSIDE both tags, so the sum silently understates the
# total — PEG (the ticker THIS FILE's own RESCUE comment already names as the 264x
# total_liabilities disaster) read 18.7B against a true ~41.5B; NI and TE broke the same
# way. Scope to tickers verified by hand against the issuer's own footing balance sheet,
# same bar as a MANUAL entry — do not widen without checking a new ticker foots.
INSTANT_SUM_TICKERS = {
    # DAKT (Daktronics) and SKY (Skyline Champion) verified 2026-08-29 against
    # quality_queue's open "total_liabilities: STALE" flags (both retired `Liabilities`
    # tags 2500+ days ago): LiabilitiesCurrent + LiabilitiesNoncurrent foots EXACTLY
    # to Assets - Equity for both (DAKT 253,665,000 = 253,665,000 at 2026-05-02; SKY
    # 574,988,000 = 574,988,000 at 2026-06-27, both 10-Q data) — 0.00% diff, no
    # caption sits outside the two tags for either issuer. REX was checked in the
    # same pass and does NOT foot (component sum 83,920,000 vs true 178,439,000 at
    # 2026-04-30, -53% off) — left OUT of this set; fincard-flag:REX:total_liabilities
    # stays open, some other caption (not LC/LN) holds the missing ~$94.5M.
    "total_liabilities": {"LW", "DAKT", "SKY"},
}
# fincard.py-033 flags any issuer where capex_software adds >20% on top of PP&E-only
# capex, asking a human to verify the two lines don't double-count. Per-ticker allowlist
# for issuers where that has been checked against the PRINTED cash-flow statement and
# the flag would otherwise re-ask the same answered question every session (fincard.py-060,
# PM ask 2026-08-26, closed by numbers 2026-08-27). The combine into fcf still happens —
# this only suppresses the review flag. Every entry needs the two verbatim quotes that
# proved it: the cash-flow statement footing to total investing (disjoint lines, not one
# subsuming the other) and, where available, the issuer's own FCF definition matching the
# card's formula. Do NOT widen to a blanket rule — capex_software is flagged in the first
# place because some issuers DO report capitalized software inside PP&E.
CAPEX_SOFTWARE_DISJOINT_VERIFIED = {
    "TLS": {
        "quote_cfs": "Cash flows from investing activities: Capitalized software development "
                      "costs ( 4,102 ) Purchases of property and equipment ( 391 ) Net cash "
                      "used in investing activities ( 4,493 )",
        "doc_cfs": "10-Q filed 2026-08-10, six months ended 2026-06-30 — 4,102 + 391 = 4,493 "
                   "exactly, footing to total investing: two disjoint lines, neither subsumes "
                   "the other",
        "quote_fcf_def": "Free Cash Flow is defined as net cash (used in) provided by operating "
                          "activities, less net purchases of property and equipment, and "
                          "capitalized software development costs.",
        "doc_fcf_def": "EX-99.2 filed 2026-08-10 — matches the card's capex = capex + "
                        "capex_software exactly",
    },
    "MKTW": {
        "quote_cfs": "Investing activities: Purchases of property and equipment ( 627 ) "
                      "Capitalized software development costs ( 992 ) Net cash used in "
                      "investing activities ( 1,619 )",
        "doc_cfs": "10-Q filed 2026-08-06, six months ended 2026-06-30 — 627 + 992 = 1,619 "
                   "exactly, footing to total investing: two disjoint lines, neither subsumes "
                   "the other",
        "quote_fcf_def": "We define Free Cash Flow as net cash provided by (used in) operating "
                          "activities less capital expenditures. We define capital expenditures "
                          "as purchases of property and equipment plus capitalized software "
                          "development costs.",
        "doc_fcf_def": "10-Q filed 2026-08-06 — matches the card's capex = capex + "
                        "capex_software exactly",
    },
}
# the OPPOSITE finding: capitalized software is ALREADY inside PP&E-only capex (or is a
# non-cash footnote addition, e.g. allocated SBC capitalized into the asset), so combining
# capex_software on top of capex double-counts. Per-ticker allowlist, same rigor as
# CAPEX_SOFTWARE_DISJOINT_VERIFIED above: every entry needs the printed cash-flow
# statement showing capex_software does NOT appear as its own investing-activities line,
# and the issuer's own FCF/capex definition tying to PP&E-only. capex_software still
# shows on the card as its own figure — only the fcf/capex COMBINATION is suppressed.
CAPEX_SOFTWARE_NONCASH_OR_INCLUDED = {
    "DOCU": {
        "quote_cfs": "Cash flows from investing activities: Purchases of marketable securities "
                     "( 97,408 ) Maturities of marketable securities 93,024 Purchases of "
                     "strategic and other investments ( 2,610 ) Purchases of property and "
                     "equipment ( 32,253 ) Net cash used in investing activities ( 39,247 )",
        "doc_cfs": "10-Q filed 2026-06-05, three months ended 2026-04-30 — no separate "
                   "'capitalized software' investing-activities line at all; the MD&A's own "
                   "words: 'net cash used in investing activities...was primarily driven by "
                   "$32.3 million in purchases of property and equipment AS WE CONTINUED TO "
                   "INVEST IN CAPITALIZED SOFTWARE DEVELOPMENT PROJECTS' — the software spend "
                   "is inside the PP&E line, not a second cash outflow.",
        "quote_fcf_def": "Free cash flow $289,435" ,
        "doc_fcf_def": "same 10-Q, non-GAAP reconciliation — CFO 321,688 - capex 32,253 = "
                       "289,435 exactly, PP&E-only; the CapitalizedComputerSoftwareAdditions "
                       "XBRL tag ($44.8M same quarter) plays no role in DocuSign's own FCF "
                       "(fincard.py-084 new-card review, 2026-09-01).",
    },
}
# PM-verified figures for lines an issuer reports ONLY in the printed statement.
# Applied in build() and never allowed to beat a real XBRL tag. Every entry needs a
# verbatim quote and the document it came from, because this dict is the one place
# on the card where a number is not machine-derived — which is exactly where a
# fabricated figure would hide. Re-key after each new filing; a manual TTM goes
# stale silently where an XBRL one would not.
MANUAL = {
    "CNDT": {
        # CNDT's XBRL debt_lt resolves to FinanceLeaseLiability (46,000,000 at 2026-06-30) —
        # the finance-lease leg ONLY, flagged LOWER BOUND on the card — because the issuer
        # tags its revolver, its 2029 senior notes and the total under concepts outside the
        # INSTANT["debt_lt"] list. The printed Note 7 table carries the whole stack; the
        # card's net_cash 161,000,000 was therefore net DEBT 490,000,000 with the wrong sign
        # (PM, session 2026-09-09T1405, re-keyed here 2026-09-10 so the Sat 2026-09-12 gated
        # teardown inherits the printed figure, not the lease leg). Same MANUAL contract as
        # the FLOW entries: verbatim quote, document named, re-key on the Q3 10-Q.
        "debt_lt": {
            "value": 697_000_000,
            "period": "instant 2026-06-30",
            "period_end": "2026-06-30",
            "formula": "Principal debt balance 722 - issuance costs/discounts 4 - current maturities 21 = 697 ($M): "
                       "revolver 144 + senior notes due 2029 520 + finance leases 46 + other 12 = 722",
            "quote": "Total Long-term Debt $ 697 $ 665",
            "doc": "10-Q filed 2026-08-10, Note 7 - Debt ('Revolving credit facility $ 144 $ 109 / Senior notes "
                   "due 2029 520 520 / Finance lease obligations 46 49 / Other 12 13 / Principal debt balance 722 691 / "
                   "Debt issuance costs and unamortized discounts ( 4 ) ( 4 ) / Less: current maturities ( 21 ) ( 22 ) / "
                   "Total Long-term Debt $ 697 $ 665'); current portion 21 is read by XBRL (LongTermDebtCurrent)",
            "entered": "2026-09-10",
        },
    },
    "LYFT": {
        # LYFT tags no cash-capex concept (companyfacts has none of the FLOW["capex"]
        # tags; CapitalizedComputerSoftwareAdditions = 0). The line is printed in
        # every cash-flow statement and the company uses it for its own FCF measure:
        # "We define free cash flow as net cash provided by (used in) operating
        # activities less purchases of property and equipment and scooter fleet."
        "capex": {
            "value": 82_754_000,
            "period": "TTM 2025-07-01..2026-06-30 (FY25 52,822 + H1'26 50,718 - H1'25 20,786)",
            "period_end": "2026-06-30",
            "formula": "FY2025 52,822,000 + H1-2026 50,718,000 - H1-2025 20,786,000",
            "quote": "Purchases of property and equipment and scooter fleet ( 50,718 ) ( 20,786 )",
            "doc": "10-Q filed 2026-08-07 (H1 legs) + 10-K filed 2026-02-11 ('( 52,822 )') — cash-flow statements",
            "entered": "2026-08-14",
        },
    },
    "BMBL": {
        # BMBL (Bumble) tags no cash-capex concept at all — companyfacts has none of the
        # FLOW["capex"] tags (checked full us-gaap namespace: only PP&E stock/depreciation
        # and unrelated PaymentsToAcquireBusinesses/Intangibles). "Capital expenditures" is
        # printed as its own cash-flow-statement line every period, same LYFT shape (a real
        # line the company just doesn't tag).
        "capex": {
            "value": 11_697_000,
            "period": "TTM 2025-07-01..2026-06-30 (FY25 11,682 + H1'26 5,935 - H1'25 5,920)",
            "period_end": "2026-06-30",
            "formula": "FY2025 11,682,000 + H1-2026 5,935,000 - H1-2025 5,920,000",
            "quote": "Capital expenditures ( 5,935 ) ( 5,920 )",
            "doc": "10-Q filed 2026-08-06 (H1 legs, period 2026-06-30) + 10-K filed 2026-03-16 "
                   "('Capital expenditures (11,682) (9,319) (14,935)', FY2025 leg) — "
                   "condensed consolidated statements of cash flows",
            "entered": "2026-09-03",
        },
    },
    "PRDO": {
        # PRDO's pretax_income tag (IncomeLossFromContinuingOperationsBeforeIncomeTaxes-
        # ExtraordinaryItemsNoncontrollingInterest) died at 2015-12-31. NOT added as a global
        # FLOW["pretax_income"] alternate: the successor tag
        # IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic is fresh through
        # 2026-06-30, but rows_for picks freshest-tag-wins across ALL alternates — adding
        # "...Domestic" globally risks silently dropping the foreign leg for any OTHER
        # issuer that still files a matching "...Foreign" split fresh (PRDO's own Foreign
        # tag died in 2014, so "Domestic" alone equals total pretax income for THIS issuer,
        # confirmed against the printed income statement's own line label, "Pretax income
        # from domestic-based operations" — not a segment split PRDO discloses further).
        "pretax_income": {
            "value": 232_429_000,
            "period": "TTM 2025-07-01..2026-06-30 (FY25 216,836 + H1'26 128,336 - H1'25 112,743)",
            "period_end": "2026-06-30",
            "formula": "FY2025 216,836,000 + H1-2026 128,336,000 - H1-2025 112,743,000",
            "quote": "PRETAX INCOME 216,836 (10-K); Pretax income from domestic-based "
                     "operations $ 128,336 / $ 112,743 (10-Q, H1'26 vs H1'25 columns)",
            "doc": "10-Q filed 2026-08-06 (H1 legs, period 2026-06-30) + 10-K filed 2026-02-19 "
                   "('PRETAX INCOME 216,836', FY2025 leg) — consolidated statements of income",
            "entered": "2026-09-03",
        },
    },
    "ONTO": {
        # ConvertibleLongTermNotesPayable (ONTO's 0.00% Convertible Senior Notes due 2031,
        # 1,471,731,000 at 2026-06-30, first issued May 2026 — the 10-Q states outright "the
        # Company has classified the 2031 Notes as a non-current liability") is NOT a safe
        # global FLOW/INSTANT debt_lt alternate despite the self-describing name: grepped
        # every card on disk and found 10 OTHER tickers (CNVS, COLL, COSM, IPW, NTNX, PLUG,
        # SNDX, SHAZW, VNET, WIX) that ALSO report this tag ALONGSIDE a separate debt
        # instrument at the same date (COLL: LongTermLoansPayable 797,824,000 +
        # ConvertibleLongTermNotesPayable 238,733,000, both real and additive; PLUG: a
        # 19,343,000 finance lease + a 577,998,000 convertible note — a 30x understatement
        # if rows_for's freshest-tag-wins pick took only one). ONTO itself is clean (this is
        # its ONLY debt-like concept, verified against the 10-Q — no double-count risk), but
        # a global alternate can't know that per-issuer; MANUAL, scoped to ONTO only
        # (fincard.py-096, 2026-09-03 — caught by the mandatory blast-radius grep BEFORE
        # shipping, not after).
        "debt_lt": {
            "value": 1_471_731_000,
            "period": "instant 2026-06-30",
            "period_end": "2026-06-30",
            "formula": "0.00% Convertible Senior Notes due 2031, principal amount, classified non-current",
            "quote": "Total senior convertible notes 1,471,731 ... the Company has classified "
                     "the 2031 Notes as a non-current liability",
            "doc": "10-Q filed 2026-08-06 (period 2026-06-30) — Note 7 debt disclosure",
            "entered": "2026-09-03",
        },
        "debt_current": {
            "value": 0,
            "period": "instant 2026-06-30",
            "period_end": "2026-06-30",
            "formula": "the 2031 Notes are classified entirely non-current; no other debt-like concept found",
            "quote": "the Company has classified the 2031 Notes as a non-current liability",
            "doc": "10-Q filed 2026-08-06 (period 2026-06-30) — Note 7 debt disclosure",
            "entered": "2026-09-03",
        },
    },
    "RMR": {
        # RMR carries two distinct, non-overlapping non-current debt lines at 2026-06-30:
        # "Mortgage notes payable, net" (138,807,000, tagged NotesPayable, already resolved
        # into debt_lt) and "Secured revolving credit facility" (25,000,000, tagged bare
        # "LineOfCredit" — not in our debt_lt/debt_current alternates at all, current or
        # noncurrent). Both sit in the SAME non-current section of the balance sheet, below
        # "Total current liabilities" and above "Total liabilities" (10-Q: maturity January
        # 22, 2028, well outside 12 months) — same INSG/SEDG/FLY shape, single-tag pick
        # missing the second instrument entirely (understating debt_lt by 25,000,000/18%).
        "debt_lt": {
            "value": 163_807_000,
            "period": "instant 2026-06-30",
            "period_end": "2026-06-30",
            "formula": "Mortgage notes payable, net 138,807,000 + Secured revolving credit facility 25,000,000",
            "quote": "Secured financing facility, net of current portion — 18,260 ... Secured "
                     "revolving credit facility 25,000 — ... Mortgage notes payable, net "
                     "138,807 136,168 (condensed consolidated balance sheet, $ in Thousands)",
            "doc": "10-Q filed 2026-08-05 (period 2026-06-30) — condensed consolidated balance sheet",
            "entered": "2026-09-03",
        },
        # Same LPLA shape: the LineOfCredit hit that leaves debt_current UNKNOWN is the
        # SAME non-current revolver draw already counted in debt_lt above (matures 2028) —
        # not a second, current instrument. The balance sheet's own "Current portion of
        # secured financing facility, net" line reads "—" (zero) at 2026-06-30 (26,326,000
        # at the prior period end only), and no other current-debt line exists.
        "debt_current": {
            "value": 0,
            "period": "instant 2026-06-30",
            "period_end": "2026-06-30",
            "formula": "no current-debt line at 2026-06-30 — Current portion of secured financing facility reads \"—\"",
            "quote": "Current portion of secured financing facility, net — 26,326 (condensed "
                     "consolidated balance sheet, $ in Thousands, current col is 2026-06-30)",
            "doc": "10-Q filed 2026-08-05 (period 2026-06-30) — condensed consolidated balance sheet",
            "entered": "2026-09-03",
        },
    },
    "INSG": {
        # INSG (Inseego) carries two distinct, non-overlapping long-term debt lines at
        # 2026-06-30: a drawn revolver (LongTermLineOfCredit) and secured notes
        # (SecuredLongTermDebt). Our tag map can only pick ONE freshest tag per concept —
        # summing them here (rather than adding a second alternate that would silently
        # replace, not add to, the first) avoids understating debt_lt by whichever leg loses
        # the pick (quality.py-043, 2026-08-25).
        "debt_lt": {
            "value": 60_291_000,
            "period": "instant 2026-06-30",
            "period_end": "2026-06-30",
            "formula": "Working Capital Facility 10,000,000 + 2029 Senior Secured Notes, net 50,291,000",
            "quote": "Working Capital Facility 10,000 0 ... 2029 Senior Secured Notes, net 50,291 41,611 "
                     "(balance sheet, $ in Thousands)",
            "doc": "10-Q filed 2026-08-06 (period 2026-06-30) — condensed consolidated balance sheet",
            "entered": "2026-08-25",
        },
    },
    "MDGL": {
        # MDGL tags Cost of sales with the standard us-gaap:CostOfGoodsAndServicesSold
        # concept (already in FLOW["cogs"]) but ONLY under
        # StatementBusinessSegmentsAxis=mdgl:ReportableSegmentMember — MDGL has exactly
        # one reportable segment, so the segment figure equals the consolidated figure,
        # but companyfacts drops every dimensional fact regardless (same mechanism as
        # the ARI/LYFT extension-tag drops, just a dimension instead of a namespace),
        # which is why the companyfacts pull reads this concept as retired at
        # 2025-03-31 ($6,233K) while the face of the income statement carries it
        # current every quarter. Confirmed by reading ix:nonFraction tags directly off
        # the filed 10-Q/10-K (companyfacts never serves this fact at all).
        "cogs": {
            "value": 109_424_000,
            "period": "TTM 2025-07-01..2026-06-30 (FY2025 56,148 + H1'26 66,854 - H1'25 13,578)",
            "period_end": "2026-06-30",
            "formula": "FY2025 56,148,000 + H1-2026 66,854,000 - H1-2025 13,578,000",
            "quote": "Cost of sales 40,007 9,065 66,854 13,578 (10-Q, Q2/H1 2026 vs 2025); "
                     "Cost of sales 56,148 6,233 (10-K, FY2025 vs FY2024)",
            "doc": "10-Q filed 2026-07-30 (H1'26/H1'25 legs) + 10-K filed 2026-02-19 (FY2025 total) "
                   "— income statements",
            "entered": "2026-08-19",
        },
    },
    "FLY": {
        # FLY carries two distinct, non-overlapping long-term debt lines at 2026-06-30 —
        # "Finance lease liability, less current portion" (1,462,000) and "Notes payable,
        # less current portion" (19,588,000) — and two current ones, "Finance lease
        # liability, current" (1,066,000) and "Notes payable, current" (7,410,000). Same
        # INSG/SEDG shape: rows_for's single-tag pick took FinanceLeaseLiabilityNoncurrent
        # alone for debt_lt (the smaller of two same-date tags, list-order tie) and
        # DebtCurrent alone for debt_current (correct value but missing the finance-lease
        # leg) — both understating. Verified against the balance sheet: Total liabilities
        # 416,298,000 includes both notes-payable legs, both finance-lease legs, plus
        # deferred revenue/warrant/other liabilities/leases not part of debt_lt/current by
        # definition (2026-09-02).
        "debt_lt": {
            "value": 21_050_000,
            "period": "instant 2026-06-30",
            "period_end": "2026-06-30",
            "formula": "Notes payable, less current portion 19,588,000 + Finance lease liability, less current portion 1,462,000",
            "quote": "Finance lease liability, less current portion 1,462 2,004 ... Notes "
                     "payable, less current portion 19,588 281,441 (condensed consolidated "
                     "balance sheet, $ in Thousands)",
            "doc": "10-Q filed 2026-08-11 (period 2026-06-30) — condensed consolidated balance sheet",
            "entered": "2026-09-02",
        },
        "debt_current": {
            "value": 8_476_000,
            "period": "instant 2026-06-30",
            "period_end": "2026-06-30",
            "formula": "Notes payable, current 7,410,000 + Finance lease liability, current 1,066,000",
            "quote": "Finance lease liability, current 1,066 1,056 ... Notes payable, "
                     "current 7,410 7,099 (condensed consolidated balance sheet, $ in Thousands)",
            "doc": "10-Q filed 2026-08-11 (period 2026-06-30) — condensed consolidated balance sheet",
            "entered": "2026-09-02",
        },
    },
    "SEDG": {
        # SEDG (SolarEdge) carries two distinct, non-overlapping long-term debt lines at
        # 2026-06-30: Convertible senior notes, net (332,332,000) and Finance lease
        # liabilities (19,171,000), both on the SAME balance sheet caption group "LONG-TERM
        # LIABILITIES". Our tag map can only pick ONE freshest tag per concept — before this
        # fix, rows_for picked FinanceLeaseLiabilityNoncurrent alone (both tags share the
        # same 2026-06-30 freshest date; list-order ties in rows_for go to whichever tag is
        # listed first, not the larger one) and the card's own fincard-flag:SEDG:debt_lt
        # text ("no other debt-like XBRL concept found") was WRONG — ConvertibleDebtNoncurrent
        # is already a debt_lt tag-map member and IS current, it just lost the tie. Same
        # INSG shape (quality.py-043): summing here avoids understating debt_lt by whichever
        # leg loses the pick — verified against the balance sheet's own "Total long-term
        # liabilities" 971,120,000 (which also includes non-debt warranty/deferred-revenue/
        # operating-lease captions the sum below correctly excludes).
        "debt_lt": {
            "value": 351_503_000,
            "period": "instant 2026-06-30",
            "period_end": "2026-06-30",
            "formula": "Convertible senior notes, net 332,332,000 + Finance lease liabilities 19,171,000",
            "quote": "Convertible senior notes, net 332,332 331,561 ... Finance lease "
                     "liabilities 19,171 18,558 (condensed consolidated balance sheet, "
                     "$ in Thousands)",
            "doc": "10-Q filed 2026-08-05 (period 2026-06-30) — condensed consolidated balance sheet",
            "entered": "2026-09-02",
        },
    },
    "LPLA": {
        # LPLA's debt_current tag (LongTermDebtCurrent) died at 2015-09-30, and
        # OtherLongTermDebt=276,000,000 at 2026-06-30 (the revolving credit facility draw)
        # matched _debt_like_hits as an unmapped debt-like concept, tripping "UNKNOWN, not
        # zero" — but it is NOT a missed line: Note 9's own table shows the $276,000,000
        # revolver is a component OF the $7,460,510,000 "Corporate Debt and Other
        # Borrowings, Net" total already captured whole by the debt_lt tag (LongTermDebt).
        # Every instrument on the maturity schedule (Term Loan A + 11 tranches of Senior
        # Notes + the Revolving Credit Facility) matures 2027 or later — nothing is due
        # within 12 months, so debt_current is genuinely, provably $0, not unknown.
        "debt_current": {
            "value": 0,
            "period": "instant 2026-06-30",
            "period_end": "2026-06-30",
            "formula": "every corporate-debt/revolver tranche matures 5/2027 or later — zero due within 12 months",
            "quote": "Term Loan A ... 12/5/2028; 2027 Senior Notes ... 5/20/2027; [...]; "
                     "Revolving Credit Facility 276,000 ... 5/20/2029; Corporate Debt and "
                     "Other Borrowings, Net $ 7,460,510 $ 7,258,694 (Note 9 - Corporate Debt "
                     "and Other Borrowings, Net)",
            "doc": "10-Q filed 2026-08-03 (period 2026-06-30) — Note 9 debt table + maturity schedule",
            "entered": "2026-09-03",
        },
    },
    "MYGN": {
        # MYGN's current "Capital expenditures" cash-flow line is tagged
        # PaymentsToAcquireOtherProductiveAssets — a real, current XBRL fact (not a
        # print-only line) — but that tag name is NOT a safe global FLOW["capex"]
        # alternate: KNX (Knight-Swift) tags an unrelated, trivial ~$0-1M/quarter line
        # with the exact same concept name while its REAL fleet capex sits under
        # PaymentsToAcquireMachineryAndEquipment — a definition collision, not a naming
        # one, caught rebuilding the whole corpus after adding it globally
        # (fincard.py-089, 2026-09-01). Scoped here instead of widening the tag map.
        "capex": {
            "value": 15_000_000,
            "period": "TTM 2025-07-01..2026-06-30 (FY2025 15,600,000 + H1'26 7,500,000 - H1'25 8,100,000)",
            "period_end": "2026-06-30",
            "formula": "FY2025 15,600,000 + H1-2026 7,500,000 - H1-2025 8,100,000",
            "quote": "Capital expenditures ( 7.5 ) ( 8.1 ) (10-Q, H1 2026 vs 2025); "
                     "Capital expenditures ( 15.6 ) ( 19.0 ) ( 63.2 ) (10-K, FY2025/24/23)",
            "doc": "10-Q filed 2026-07-31 (H1'26/H1'25 legs) + 10-K filed 2026-02-24 (FY2025 total) "
                   "— cash-flow statements, tag PaymentsToAcquireOtherProductiveAssets",
            "entered": "2026-09-01",
        },
    },
}


def _get(url):
    # SEC through the box's one SEC door first (secdoor.py; max_age 0, so as fresh as a
    # direct GET); the three lines below are the unchanged fallback when the desk can't answer.
    try:
        body = secdoor.fetch(url, timeout=45)
    except secdoor.Unavailable:
        pass
    else:
        if body is None:
            raise secdoor.absent(url)
        return json.loads(body)
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=45) as r:
        data = json.loads(r.read())
    time.sleep(0.15)
    return data


def resolve_cik(tk, override=None):
    if override:
        return str(override).zfill(10)
    cache = ENGINE / "agent" / "data" / "cik_map.json"
    try:
        m = json.loads(cache.read_text())
    except Exception:
        raw = _get("https://www.sec.gov/files/company_tickers.json")
        m = {v["ticker"].upper(): str(v["cik_str"]).zfill(10) for v in raw.values()}
    # The EXACT ticker is always tried, whatever its length. The `>= 2` guard below exists
    # for the DERIVED fallbacks (a class-share guess like tk[:-1] on a 2-letter ticker is a
    # 1-character shot in the dark), and applying it to the exact ticker too meant no
    # one-letter ticker could ever resolve. `L` is Loews Corp, CIK 60086, an S&P 500 name
    # the Bench surfaced with evidence — it failed to card every night, silently, as
    # "no CIK".
    if m.get(tk):
        return m[tk]
    for cand in (tk[:-1] + "A", tk[:-1] + "K", tk[:-1] + "B", tk[:-1]):
        if len(cand) >= 2 and m.get(cand):
            return m[cand]
    raise SystemExit(f"{tk}: no CIK (pass --cik N)")


def _days(a, b):
    return (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days


# st_investments tags that can be a TOTAL (current + non-current): with one of these as the
# current figure, adding lt_securities would count the non-current part twice
_STI_MAYBE_TOTAL = {"AvailableForSaleSecuritiesDebtSecurities", "TradingSecurities",
                    "MarketableSecurities"}
# "other" debt buckets: an issuer may tag a whole debt line this way (XYZ), but CLBT tags its
# "other long-term liabilities" line with OtherLongTermDebtNoncurrent in 6-Ks only, never on a
# 20-F balance sheet, and says "We do not have any credit facilities" (memo 2026-12-16)
OTHER_BUCKET_DEBT = {"OtherLongTermDebtNoncurrent", "OtherLongTermDebtCurrent"}


def _deposit_interest_evidence(gaap, asof, max_days=400):
    """The newest positive interest income on deposits with banks ending within ~a year of
    the balance sheet, or None. It is what turns DepositsAssetsCurrent (a security deposit,
    by the tag's definition) into bank money: a security deposit earns no interest line."""
    rows = [r for r in ((gaap.get("InterestIncomeDepositsWithFinancialInstitutions") or {})
                        .get("units", {}).get("USD") or [])
            if r.get("end") and (r.get("val") or 0) > 0 and abs(_days(r["end"], asof)) <= max_days]
    return max(rows, key=lambda r: (r["end"], r.get("filed") or "")) if rows else None


def _net_cash_extras(F, gaap, stale=()):
    """Liquid assets beside cash and st_investments that belong in net cash: non-current
    marketable securities, and current bank deposits when the issuer earns interest on them.
    Each counts only off the SAME balance sheet as cash (the FOXXW mixed-date lesson).
    Returns (amount, formula parts, flags)."""
    ca = (F.get("cash") or {}).get("asof")
    total, parts, flags = 0.0, [], []
    if not ca:
        return total, parts, flags
    for name in ("lt_securities", "deposits"):
        f = F.get(name) or {}
        v = f.get("value")
        if name in stale or not v:
            continue
        if f.get("asof") != ca:
            flags.append(f"{name.upper()} OFF-DATE: {v:,.0f} ({f.get('tag')}) is dated "
                         f"{f.get('asof')}, not the {ca} balance sheet cash comes from — "
                         f"EXCLUDED from net_cash (mixed-date sum).")
            continue
        if name == "lt_securities" and (F.get("st_investments") or {}).get("tag") in _STI_MAYBE_TOTAL:
            flags.append(f"LT_SECURITIES NOT ADDED: {v:,.0f} ({f.get('tag')}) left out of "
                         f"net_cash because st_investments is "
                         f"{F['st_investments']['tag']}, which can already include the "
                         f"non-current part.")
            continue
        if name == "deposits":
            ev = _deposit_interest_evidence(gaap, ca)
            if not ev:
                flags.append(f"DEPOSITS NOT ADDED: {v:,.0f} (DepositsAssetsCurrent at {ca}) is "
                             f"a security deposit by the tag's definition and the issuer reports "
                             f"no interest income on bank deposits — left out of net_cash. If "
                             f"the balance sheet calls it bank deposits, net cash is understated "
                             f"by up to that much.")
                continue
            f["note"] = (f"counted in net_cash as bank deposits: the issuer reports "
                         f"InterestIncomeDepositsWithFinancialInstitutions {ev['val']:,.0f} "
                         f"for the period ending {ev['end']}")
        total += v
        parts.append(f"{name} {v:,.0f}")
    return total, parts, flags


def _quarantine_other_bucket_debt(F, bs_date):
    """A debt figure from an 'other' bucket tag that is NOT on the balance sheet the card
    reads (bs_date) is excluded like a stale tag: it then goes to the filing rescue and the
    zero-proof, and stays loudly UNKNOWN if neither settles it. Returns the names marked.
    Only the other bucket: a real debt tag dated before the balance sheet (APP's annual-only
    finance leases) is kept, because dropping debt is the direction that flatters."""
    marked = []
    for n in ("debt_lt", "debt_current"):
        f = F.get(n) or {}
        if (f.get("STALE") or f.get("tag") not in OTHER_BUCKET_DEBT or not f.get("asof")
                or not bs_date or f["asof"] >= bs_date):
            continue
        f["STALE"] = (f"off-date 'other' debt bucket: {f['tag']} last at {f['asof']}, not on "
                      f"the {bs_date} balance sheet — not proof of borrowing")
        marked.append(n)
    return marked


def senior_preferred(F):
    """(value, asof) of a preferred liquidation preference that is a LIVE senior claim on the
    balance sheet EV is built from, else (0, None). fincard.py-269 (COO 2026-09-26): EV was
    market_cap - net_cash with the preferred left out, although the card already read it for
    common book value — ARI's Series B-1 ($169,260,000 liquidation preference, inside
    StockholdersEquity) understated both EV and the CASH CLAIM pro-forma EV by exactly that.
    Counted only when it is as current as the cash figure: most tagged preferences on the
    corpus are years-old convertible preferred that converted at IPO (TMDX 2019, PL 2021),
    and adding one of those would invent a claim that no longer exists."""
    pf = F.get("preferred_liq_pref") or {}
    v, a = pf.get("value"), pf.get("asof")
    ca = (F.get("cash") or {}).get("asof")
    if v and v > 0 and a and ca and a >= ca:
        return v, a
    return 0, None


def _partial_period_days(fig):
    """Day-count if `fig` (an F[name] entry) is a single YTD period with no TTM/FY on
    file yet, else None. fincard.py-045 caught this for FCF alone (2026-08-25); 068
    (PM, 2026-08-27) found ev_over_revenue, ev_over_ebitda, debt_over_ebitda and pe
    dividing the same point-in-time balance by an un-annualized partial-year flow."""
    if fig and "single period on file" in (fig.get("period") or "") \
            and fig.get("period_start") and fig.get("period_end"):
        return _days(fig["period_start"], fig["period_end"])
    return None


def _same_period(fig_a, fig_b, tol_days=7):
    """True if two F[name] entries cover the same window (start AND end within
    tol_days of each other — small slop for 52/53-week fiscal calendars tagging the
    'same' TTM a few days apart). fincard.py-092 PERIOD GATE: an accounting identity
    across two figures only holds when they are measured over the SAME period; flat
    run-rate annualizing a partial YTD figure to compare against a DIFFERENT window's
    TTM (e.g. eps YTD Jan-Jun vs net_income TTM Jul-Jun) is not reconstructing the
    true TTM, it is comparing two unrelated numbers and calling the gap a defect."""
    if not (fig_a and fig_b and fig_a.get("period_start") and fig_a.get("period_end")
            and fig_b.get("period_start") and fig_b.get("period_end")):
        return False
    return (abs(_days(fig_a["period_start"], fig_b["period_start"])) <= tol_days
            and abs(_days(fig_a["period_end"], fig_b["period_end"])) <= tol_days)


# PERIODIC reports carry primary financial statements; a proxy/registration/annual-
# report-to-shareholders does not, even when it prints the SAME concept in a table
# (Pay-versus-Performance, say-on-pay). fincard.py-079: JAKK's DEF 14A (filed
# 2026-04-22) tagged FY2025 NetIncomeLoss as 9,871,000,000 in its PvP table — 1000x
# the true 9,871,000 the 10-K (filed 2026-03-02) reported for the SAME (start,end) —
# and "latest-filed wins" with no form filter let the proxy overwrite the audited
# statement. Matched by prefix so amendments (/A) rank with their parent form.
_PERIODIC_FORM_PREFIXES = ("10-K", "10-Q", "8-K", "20-F", "40-F")


def _form_rank(form):
    """0 for a periodic report (10-K/10-Q/8-K/20-F/40-F, any /A), 1 for anything
    else (DEF 14A/14C, ARS, S-1, ...). Lower rank always wins a tie; see _better()."""
    return 0 if (form or "").startswith(_PERIODIC_FORM_PREFIXES) else 1


def _better(new_row, old_row):
    """True if new_row should replace old_row in the dedup dicts below: a periodic
    report always beats a non-periodic one for the same (start,end), REGARDLESS of
    filed date; only within the same rank does the later filing win (a real
    restatement)."""
    if old_row is None:
        return True
    nr, org = _form_rank(new_row.get("form")), _form_rank(old_row.get("form"))
    if nr != org:
        return nr < org
    return (new_row.get("filed") or "") > (old_row.get("filed") or "")


def _pick_flow(entries, derive=True):
    """Raw XBRL duration entries -> (quarters, annuals), deduped by end date, a
    periodic report (10-K/10-Q/8-K/20-F/40-F) always outranks a proxy/registration
    filing for the same period; ties within a rank go to the latest-filed (a real
    restatement). Quarters include values DERIVED from YTD differences (10-Q
    cash-flow statements report YTD: Q_n = YTD_n - YTD_{n-1}); derive=False for
    stock measures (FLOW_AVG) where that subtraction is meaningless."""
    direct_q, ytd, fy = {}, {}, {}
    for e in entries:
        s, en = e.get("start"), e.get("end")
        if not s or not en or e.get("val") is None:
            continue
        d = _days(s, en)
        row = {"value": e["val"], "start": s, "end": en,
               "form": e.get("form"), "filed": e.get("filed")}
        if 75 <= d <= 100:
            if _better(row, direct_q.get(en)):
                direct_q[en] = row
        elif 350 <= d <= 380:
            if _better(row, fy.get(en)):
                fy[en] = row
        elif 160 <= d <= 290:  # 6- or 9-month YTD
            key = (s, en)
            if _better(row, ytd.get(key)):
                ytd[key] = row
    # derive quarters from YTD chains sharing a fiscal-year start. The FY row joins
    # its chain too: Q4 = FY - 9-month YTD (without it, TTM never assembles for
    # issuers whose 10-Q cash-flow statements are YTD-only, e.g. LYFT).
    chains = {}
    for (s, en), row in ytd.items():
        chains.setdefault(s, []).append(row)
    for s, rows in (chains.items() if derive else ()):
        seq = sorted(rows + [r for r in direct_q.values() if r["start"] == s]
                     + [r for r in fy.values() if r["start"] == s],
                     key=lambda r: r["end"])
        for i in range(1, len(seq)):
            gap = _days(seq[i - 1]["end"], seq[i]["end"])
            if 75 <= gap <= 100 and seq[i]["end"] not in direct_q:
                direct_q[seq[i]["end"]] = {
                    "value": seq[i]["value"] - seq[i - 1]["value"],
                    "start": (dt.date.fromisoformat(seq[i - 1]["end"]) + dt.timedelta(days=1)).isoformat(),
                    "end": seq[i]["end"], "form": seq[i].get("form"),
                    "filed": seq[i].get("filed"), "derived": "ytd-diff"}
    return sorted(direct_q.values(), key=lambda r: r["end"], reverse=True), \
        sorted(fy.values(), key=lambda r: r["end"], reverse=True), \
        sorted(ytd.values(), key=lambda r: r["end"], reverse=True)


def _contig(qs):
    return all(abs(_days(qs[i + 1]["end"], qs[i]["start"])) <= 6 for i in range(len(qs) - 1))


def _ttm(quarters, annuals, ytd=None, mode="sum"):
    if mode == "avg" and quarters:
        # stock measure (a weighted-average count): average the most recent contiguous
        # run of directly-reported quarters — never a sum, and never fewer than the
        # freshest annual can offer. 10-Ks print no Q4 column for these, so a clean
        # 4-quarter run rarely exists; 2 or 3 current quarters beat a year-old FY average.
        run = [quarters[0]]
        for q in quarters[1:4]:
            if abs(_days(q["end"], run[-1]["start"])) <= 6:
                run.append(q)
            else:
                break
        # a single quarter reported off-scale by a filer must not corrupt the average
        # silently — TBLA's own 2026-08-05 10-Q restated Q2-2026 diluted shares as
        # 291,392,907,000 against every neighboring quarter's ~290-345 MILLION, and
        # "latest-filed" blended it straight into a 145,840,835,622-share average
        # (fincard.py-080). The run being averaged is too small a sample to judge by
        # itself (2 quarters: which of the 2 is "the outlier" is ambiguous on its own,
        # and TBLA's corrupted quarter has no clean alternate fact at all) — the
        # established scale comes from quarters OUTSIDE this run plus the freshest
        # annuals, a pool the same restatement is far less likely to have corrupted
        # in its entirety. A run member more than 5x (or under 1/5x) that reference
        # median is dropped from the average and named, rather than blended in.
        note = ""
        ref_pool = [q["value"] for q in quarters[len(run):] if q["value"]] + \
            [a["value"] for a in annuals[:2] if a["value"]]
        if ref_pool:
            ref_pool = sorted(abs(v) for v in ref_pool)
            ref_med = ref_pool[len(ref_pool) // 2]
            if ref_med:
                clean = [x for x in run if 0.2 <= abs(x["value"]) / ref_med <= 5]
                dropped = [x for x in run if x not in clean]
                if dropped and clean:
                    note = (" — excluded " + "; ".join(
                        f"{d['end']}={d['value']:,.0f}" for d in dropped) +
                        f" (>5x the established scale ~{ref_med:,.0f}; likely a "
                        "restated fact scaled wrong)")
                    run = clean
        if not annuals or run[0]["end"] > annuals[0]["end"]:
            return (sum(x["value"] for x in run) / len(run),
                    f"avg of {len(run)} direct quarter(s) {run[-1]['start']}..{run[0]['end']}" + note,
                    run[0]["end"], run[-1]["start"])
    q_result = None
    if len(quarters) >= 4:
        qs = quarters[:4]
        if _contig(qs) and 350 <= _days(qs[3]["start"], qs[0]["end"]) <= 380:
            how = "incl. ytd-diff derived" if any(q.get("derived") for q in qs) else "4 direct 10-Q quarters"
            total = sum(x["value"] for x in qs)
            if mode == "avg":
                # a stock measure (e.g. weighted-average share count) is never summed —
                # this branch is normally pre-empted by the run[0] > annuals[0] check
                # above, but a tie or a stale run falls through here and must still
                # average, not sum (fincard.py-131: a tie was returning ~4x the true count)
                avg_how = " (incl. ytd-diff derived)" if any(q.get("derived") for q in qs) else ""
                q_result = (total / 4.0, f"avg of 4 direct 10-Q quarters {qs[3]['start']}..{qs[0]['end']}{avg_how}",
                            qs[0]["end"], qs[3]["start"])
            else:
                q_result = (total, f"TTM {qs[3]['start']}..{qs[0]['end']} ({how})",
                            qs[0]["end"], qs[3]["start"])
    a_result = None
    if annuals:
        a = annuals[0]
        a_result = (a["value"], f"FY {a['start']}..{a['end']} (no verified TTM — annual used)",
                    a["end"], a["start"])
    y_result = None
    if ytd:
        # newly-registered issuer: only one YTD period on file, no prior quarters/FY to
        # build a TTM or even a clean quarter from — carry the YTD figure honestly labeled
        # rather than drop it (MBGL: single 10-Q on file, caught by fincheck 2026-08-13)
        y = ytd[0]
        y_result = (y["value"], f"YTD {y['start']}..{y['end']} (single period on file — no TTM/FY yet)",
                    y["end"], y["start"])
    # None of these three shapes is automatically the FRESHEST answer — an issuer that
    # switches disclosure cadence leaves an old-but-structurally-valid candidate sitting
    # next to fresher data in a shape the code used to rank below it. LEU's sbc: 4
    # contiguous quarters exist but stop in 2017, 8 years behind the FY2025 annual.
    # ALGT's sbc: the only FY-duration filing of this tag is from 2020 (this tag is a
    # 10-Q-only equity-rollforward line — no fresher annual will EVER exist), while
    # 2026-06-30 YTD data sat right there, ranked last by the old fixed priority order.
    # Listed in this order so a tie on end-date still prefers the higher-quality shape
    # (a verified 4-quarter TTM over a single annual over a partial-year YTD).
    candidates = [c for c in (q_result, a_result, y_result) if c is not None]
    if not candidates:
        return None, None, None, None
    return max(candidates, key=lambda c: c[2])


def _prior_ttm(quarters, annuals, mode="sum"):
    if len(quarters) >= 8 and _contig(quarters[4:8]):
        tot = sum(x["value"] for x in quarters[4:8])
        if mode == "avg":
            return tot / 4.0, f"avg of 4 quarters to {quarters[4]['end']}", quarters[4]["end"]
        return tot, f"TTM to {quarters[4]['end']}", quarters[4]["end"]
    if len(annuals) >= 2:
        return annuals[1]["value"], f"FY to {annuals[1]['end']}", annuals[1]["end"]
    return None, None, None


def _price(tk):
    try:
        key = json.loads((ENGINE / "config" / "keys.json").read_text()).get("finnhub", "")
        with urllib.request.urlopen(
                f"https://finnhub.io/api/v1/quote?symbol={tk}&token={key}", timeout=15) as r:
            return json.loads(r.read()).get("c") or None
    except Exception:
        return None


def _cik_tickers(cik):
    """Every ticker SEC has ever registered under this CIK (submissions API), primary
    (common) first. [] on any failure — never blocks the card. Used to catch the FTAIM
    class of error (quality.py-043, 2026-08-25): FTAI Aviation Ltd. registers FIVE tickers
    at one CIK — FTAI (common) plus FTAIM/FTAIN/FTAIO/FTAIP (four preferred series) — and
    dei:EntityCommonStockSharesOutstanding is COMMON-only. Multiplying the parent's common
    share count by a preferred ticker's quote (FTAIM $27.42 x 102.7M common shares) is a
    type error, not a data-quality gap: it computed $2.82B against Finnhub's real $21.54B
    common-stock market cap, a 7.6x miss the "multi-class shares" flag text could not
    explain because there is no multi-class dei split to rescue here at all."""
    try:
        return _get(f"https://data.sec.gov/submissions/CIK{cik}.json").get("tickers") or []
    except Exception:
        return []


def _finnhub_mktcap(tk):
    """SECOND-SOURCE CROSS-CHECK ONLY, never a figure source (first-hand doctrine)."""
    try:
        key = json.loads((ENGINE / "config" / "keys.json").read_text()).get("finnhub", "")
        with urllib.request.urlopen(
                f"https://finnhub.io/api/v1/stock/profile2?symbol={tk}&token={key}", timeout=15) as r:
            v = json.loads(r.read()).get("marketCapitalization")
        return v * 1e6 if v else None  # Finnhub reports $M
    except Exception:
        return None


def _finnhub_avg_volume(tk):
    """Average daily SHARE volume (fincard.py-177): /quote has no volume field and
    /stock/candle 403s on this key's tier (checked 2026-09-08 — premium-only). /stock/
    metric IS on this tier and carries 3MonthAverageTradingVolume / 10DayAverageTrading-
    Volume, both in MILLIONS of shares/day. 3-month preferred — the liquidity rule this
    feeds (STRATEGY-PROPOSAL-v3 SECTION 1: a position <= 1% of ADV) wants a stable
    trading-liquidity baseline, not a 10-day window a single news day can spike or
    starve; 10-day used only when 3-month is absent (a recent IPO/spin-off with no
    3-month history yet). Returns (shares_per_day, window_label) or (None, None)."""
    try:
        key = json.loads((ENGINE / "config" / "keys.json").read_text()).get("finnhub", "")
        with urllib.request.urlopen(
                f"https://finnhub.io/api/v1/stock/metric?symbol={tk}&metric=all&token={key}",
                timeout=15) as r:
            m = json.loads(r.read()).get("metric", {}) or {}
        v3, v10 = m.get("3MonthAverageTradingVolume"), m.get("10DayAverageTradingVolume")
        if v3:
            return v3 * 1e6, "3-month"
        if v10:
            return v10 * 1e6, "10-day"
        return None, None
    except Exception:
        return None, None


# --------------------------------------------------------------------- flag triage
# 2026-08-18. The unknowns register carried 161 NEEDS-KEY rows and 104 of them were STALE
# flags with a MEDIAN of 1,734 days behind. Read by class rather than by count: a
# BALANCE-SHEET line that goes stale is a real defect — the issuer retagged it, or it went
# to zero and we print "stale" instead of 0 (the ARI debt_lt and HUT $7.6B class). But a
# FLOW that stops being reported usually means THE COMPANY STOPPED DOING IT. `acquisitions`
# alone raised 21 flags, on a concept no derived value reads, and every one of them meant
# "has not bought anything recently".
#
# Flagging both the same way is worse than not flagging: 28 rows of guaranteed noise train
# the reader to skim a list whose entire value is that it is short. The episodic flows below
# stay excluded from derived values (that part was never wrong) and are recorded as
# `not_reported` rather than raising a flag.
#
# Deliberately NARROW. A concept belongs here only if a healthy company can legitimately
# report nothing for it, period after period. Everything else keeps flagging loudly.
EPISODIC_FLOWS = {
    "acquisitions",     # no deal this year is the normal case, not a data defect
    "buybacks",         # a company can simply not repurchase
    "dividends_paid",   # non-payers report nothing, forever
}
# concepts that exist ONLY as an internal fallback input for a derived value (never
# read directly, never shown as a headline figure) — a stale one must still be
# excluded from ttm_vals (an op_income_calc built on a 5-year-old CostsAndExpenses
# would be as wrong as using a stale op_income directly), but raising its own flag is
# pure noise for the ~85% of tickers that never touch it: costs_and_expenses matters
# only to CXW's op_income_calc fallback, and adding it to FLOW put a "STALE" flag on
# BKH/CIFR/FCELB/FIS/KLAC/LBRDP that had never used the concept before (2026-08-18).
# capex_software (fincard.py-033, 2026-08-21) is the same shape: it feeds the capex/fcf
# build only for issuers currently tagging it, but companyfacts keeps a dead data point
# for issuers that tagged it once and stopped (CDNS last 2021-01-02, GRPN 2012-06-30,
# FIS 2014-06-30, HGV 2017-12-31) — without this, adding the concept put a fresh "STALE"
# flag on all four the day it shipped, none of which had ever used it before either.
# The individual figure still carries its own STALE marker (build()'s quarantine loop
# sets F["capex_software"]["STALE"] before this set is even consulted) — only the
# card-level flags list, the one a human actually scans, stays quiet for issuers where
# it was never material.
AUX_ONLY_FLOWS = {"costs_and_expenses", "capex_software", "bank_net_interest_income",
                   "bank_interest_income_gross", "bank_noninterest_income"}

# Concepts any US-GAAP filer must report. Their absence is a TAXONOMY problem (usually an
# IFRS filer) rather than a tag-mapping problem — see the check at the end of build().
# Balance-sheet and income-statement DETAIL that no derived value on any card consumes.
# Determined empirically from the `formula` string of every derived value across all 85
# cards, then checked by hand — the empirical pass alone is NOT enough: ebitda_approx writes
# "D&A" rather than "dna" and would have been wrongly listed here.
#
# Concepts that ARE consumed and therefore keep flagging loudly: interest_expense
# (interest_coverage), gross_profit (gross_margin_pct), dna (ebitda_approx), sbc
# (sbc_pct_revenue), total_assets and total_liabilities (the footing identity), and
# everything feeding net_cash / EV / FCF / BVPS.
#
# A stale `goodwill` tag used to change no number this book acts on. Raising it to the
# same flag list as a stale `debt_lt` is how a flag list becomes wallpaper — 50 of 99
# open rows on 2026-08-18 were exactly this. Recorded on the figure, left off the card's
# flags — UNTIL fincard.py-141 (2026-09-05) added tangible_book/tangible_book_per_share,
# which DO consume goodwill and intangibles. The self-check below caught this the same
# night: `goodwill`/`intangibles` moved out of DISPLAY_ONLY so a stale tag flags loudly
# again, same as debt_lt already does for net_cash.
#
# eps_diluted/shares_diluted_wavg moved out for the SAME reason (fincard.py-152, coo
# 2026-09-06 / numbers 2026-09-08), found by the same mechanism this comment already
# describes for goodwill: they ARE consumed, by the income-identity cross_check just
# below (eps_diluted x shares_diluted_wavg ~= net_income). WMG's eps_diluted was
# 5,546 days stale (last filed 2011-06-30, on a card built today with net_income TTM to
# 2026-06-30) and, under DISPLAY_ONLY, recorded as `not_reported` — a label copied from
# EPISODIC_FLOWS ("the company stopped doing the thing") that is WRONG for EPS: a
# company posting 672,000,000 of TTM net income reports EPS every quarter, so a missing
# current eps_diluted tag is a tag-resolution failure, not an issuer fact, and deserves
# the same loud STALE flag a 3,013-day-old debt_current tag already gets. The silent
# quarantine also deleted both from ttm_vals, which is why the income-identity check
# below found nothing to compare and wrote no cross_check entry at all on six cards
# (IQST, LBRDP, SEATW, SLNG, WMG, XRXDW) — see the "skipped: stale" branch added there.
DISPLAY_ONLY = {
    "receivables", "inventory", "ppe_net", "operating_lease_liab",
    "lt_investments", "rnd", "sga", "acquisitions",
}

UNIVERSAL = ("revenue", "net_income", "cfo", "cash", "equity", "total_assets")



# ------------------------------------------------------- rescue from the filing itself
# companyfacts serves only the standard us-gaap dictionary and silently drops every number
# a company files under a label it invented. Measured 2026-08-18: ARI files 370 facts under
# `ari:`, ARES 732 under `ares:`, FC 70, LBRDP 77 — none of which reach us. ARI's card
# printed $1.24B of net cash against a true $868M because its $371,428,000 of debt lives in
# `ari:DebtRelatedToRealEstateOwnedHeldForInvestment`. The COO re-derived that by hand from
# the printed statement on 2026-08-16; it was machine-readable the whole time.
#
# The error is one-directional — an omitted liability always flatters — so this failure
# manufactures apparent net-cash bargains, which is exactly what this book screens for.
#
# So when a balance-sheet concept is missing or stale, go read the filing. Adoption is
# allowed ONLY when the period matches exactly and the answer is unambiguous; anything else
# keeps its flag and now NAMES the candidates instead of leaving the PM to find them.
# Keywords are matched at the START of the tag name, never anywhere inside it, and TOTALS
# are not rescuable at all.
#
# The first version of this table matched substrings and shipped five wrong numbers in one
# rebuild: `total_liabilities` keyed on "liabilities", so it adopted
# `vhi:EmployeeRelatedLiabilitiesNoncurrent` ($4.3M) and `peg:CustomerCollateralLiabilities`
# ($157M) AS TOTAL LIABILITIES — PEG's real total is ~$41.5B against $58.8B of assets, so
# that one was wrong by 264x. It passed the uniqueness test because a filing contains
# exactly one such consolidated fact at that date. Unique is not the same as right.
#
# A TOTAL can never be recovered by name-matching a component, so totals are gone from this
# table permanently. `goodwill` must not swallow `GoodwillAndIntangibleAssets`, which is a
# combined line and a different number.
RESCUE = {
    "debt_lt": ["debt", "longtermdebt", "borrowings", "notespayable", "loanspayable",
                "seniornotes"],
    "debt_current": ["debtcurrent", "shorttermborrowings", "currentportion",
                     "notespayablecurrent"],
    "st_investments": ["shortterminvestments", "marketablesecuritiescurrent"],
    "lt_investments": ["longterminvestments", "marketablesecuritiesnoncurrent"],
    "goodwill": ["goodwill"],
    "inventory": ["inventory", "inventories"],
}
# tag names that must never be adopted for a concept even if they match its prefix
RESCUE_VETO = {
    "goodwill": ("andintangible", "andother"),
    "debt_lt": ("issuancecost", "discount", "premium"),
}


def _plausible(name, value, F):
    """The accounting identity as a guard rail. A rescued figure has no human reviewing it,
    so it must survive arithmetic that a wrong number cannot.

    This is the check that would have caught the total_liabilities disaster: $157M against
    $58.8B of assets and $17.3B of equity fails on sight."""
    if value is None or value <= 0:
        return False, "non-positive"
    ta = (F.get("total_assets") or {}).get("value")
    tl = (F.get("total_liabilities") or {}).get("value")
    if name in ("debt_lt", "debt_current"):
        if tl and value > tl * 1.02:
            return False, f"{value:,.0f} exceeds total liabilities {tl:,.0f}"
        if ta and value > ta:
            return False, f"{value:,.0f} exceeds total assets {ta:,.0f}"
    if name in ("goodwill", "inventory", "st_investments", "lt_investments"):
        if ta and value > ta:
            return False, f"{value:,.0f} exceeds total assets {ta:,.0f}"
    return True, ""


# dei:EntityCommonStockSharesOutstanding is a MANDATORY cover-page tag every 10-Q/10-K
# carries, so a stale companyfacts value looks like a data gap but almost never is one:
# companyfacts serves only the NON-dimensional default-context fact, and a multi-class
# issuer tags shares outstanding PER CLASS with a dimension (ClassOfStockAxis or
# similar), which companyfacts drops entirely — the same drop-dimensional-facts
# behavior documented above for balance-sheet concepts, just on a dei tag instead of a
# us-gaap one. Measured 2026-08-18: VICR's last non-dimensional fact was 2015-04-24
# (26,978,949 shares) while its 2026-07-29 10-Q carries two dimensional facts totaling
# 46,106,732 — computed market cap corrected from a 0.63 Finnhub ratio to 1.07. Same
# shape confirmed for GEL (2014-02-24 -> current, ratio 0.73 -> 1.00), LEU (2022-03-01
# -> current, 0.65 -> 0.95), ATROB (2023-03-06 -> current, 0.75 -> 1.00), TBLA
# (2024-10-31 -> current, transitioned to dimensional reporting since).
def _shares_out_rescue(cik, tk):
    """Read the latest 10-Q/10-K's own XBRL instance for every
    EntityCommonStockSharesOutstanding fact (any dimension) at the freshest instant
    found. Returns (value, asof, n_classes) or None. Never raises.

    Summing every class is right for a genuine dual/multi-class COMMON structure
    (VICR/GEL/LEU/ATROB: each class carries identical economic rights, so total
    shares x one class's price IS the market cap) but wrong for an Up-C-style
    holding company where "classes" are structurally different instruments — ARES
    tags five dei figures (223.96M / 3.49M / 1,000 / 102.83M / 30M) and only the
    223.96M is the publicly-traded Class A; the other four are non-economic voting
    shares and AOG/LP-style units that do not price 1:1 with Class A. Summing all
    five overcorrected ARES's market-cap check from a 0.46 Finnhub ratio to 1.60 —
    WORSE than the stale figure it replaced (2026-08-18). Fetch Finnhub's own
    market-cap figure (second-source cross-check only, per doctrine) and pick
    whichever of {sum of all classes, largest class alone} lands closer — never
    assume the sum is right just because there is more than one class."""
    try:
        import sys as _s, pathlib as _p
        _s.path.insert(0, str(_p.Path(__file__).resolve().parent))
        import xbrlfacts as X
        acc, form, fdate, _doc = X.latest_filing(cik)
        if not acc:
            return None
        fs = X.facts(cik, acc)
    except Exception:
        return None
    hits = [f for f in fs if f.get("tag") == "EntityCommonStockSharesOutstanding"
            and f.get("instant") and f.get("number")]
    if not hits:
        return None
    newest = max(h["instant"] for h in hits)
    at_newest = [h for h in hits if h["instant"] == newest]
    n = len(at_newest)
    total = sum(h["number"] for h in at_newest)
    if n == 1:
        return total, newest, n
    largest = max(h["number"] for h in at_newest)
    px, fh_mc = _price(tk), _finnhub_mktcap(tk)
    if px and fh_mc:
        err_sum = abs(px * total - fh_mc) / fh_mc
        err_largest = abs(px * largest - fh_mc) / fh_mc
        if err_largest < err_sum:
            return largest, newest, 1
    return total, newest, n


def _rescue_instant(card, F, cik, wanted, asof):
    """Try the issuer's own filing for concepts companyfacts could not serve.
    Returns the number of concepts rescued. Never raises — a failed rescue leaves the
    existing flag exactly as it was."""
    if not wanted or not asof:
        return 0
    try:
        import sys as _s, pathlib as _p
        _s.path.insert(0, str(_p.Path(__file__).resolve().parent))
        import xbrlfacts as X
        acc, form, fdate, _doc = X.latest_filing(cik)
        if not acc:
            return 0
        fs = X.facts(cik, acc)
    except Exception as e:
        card["flags"].append(f"filing-rescue unavailable ({type(e).__name__}) — "
                             f"extension-tagged figures may be missing")
        return 0
    ext = X.namespaces(fs).get("extensions") or {}
    n = 0
    for name in wanted:
        kws = RESCUE.get(name)
        if not kws:
            continue
        uniq, cands = X.resolve_instant(fs, kws, asof)
        # prefix-anchored, and vetoed names dropped: "contains the word" is not a match
        def _ok_tag(f):
            t = f["tag"].lower()
            if any(v in t for v in RESCUE_VETO.get(name, ())):
                return False
            return any(t.startswith(k) for k in kws)
        cands = [c for c in cands if _ok_tag(c)]
        vals = {c["number"] for c in cands}
        uniq = cands[0] if (len(vals) == 1 and cands) else None
        if uniq is not None:
            ok, why = _plausible(name, uniq["number"], F)
            if not ok:
                card["flags"].append(
                    f"{name}: filing candidate REJECTED by the accounting identity — "
                    f"{uniq['ns']}:{uniq['tag']} = {uniq['number']:,.0f} ({why}). "
                    f"Left unresolved rather than adopted.")
                continue
        if uniq is not None:
            F[name] = {"value": uniq["number"], "unit": "USD", "asof": asof,
                       "tag": f"{uniq['ns']}:{uniq['tag']}", "form": form, "filed": fdate,
                       "source": "filing-extension",
                       "note": (f"NOT in companyfacts — read from the issuer's own filing "
                                f"({form} filed {fdate}, accession {acc}). companyfacts "
                                f"serves only us-gaap and drops the `{uniq['ns']}:` namespace. "
                                f"Period-matched to the {asof} balance sheet and consolidated "
                                f"(no segment dimensions).")}
            # the flag this rescue answers is no longer true
            card["flags"] = [f for f in card["flags"] if not f.startswith(f"{name}: ")]
            card.setdefault("rescued", []).append(
                {"concept": name, "tag": F[name]["tag"], "value": uniq["number"],
                 "asof": asof, "from": f"{form} {fdate}"})
            n += 1
        elif cands:
            vals = sorted({c["number"] for c in cands})
            card["flags"].append(
                f"{name}: AMBIGUOUS in the filing — {len(cands)} consolidated facts dated "
                f"{asof} with {len(vals)} distinct values "
                f"({', '.join(f'{v:,.0f}' for v in vals[:4])}); tags: "
                f"{', '.join(sorted({c['ns'] + ':' + c['tag'] for c in cands})[:3])}. "
                f"A person must pick one — do NOT guess.")
    if n:
        card.setdefault("_doc_rescue", f"{n} concept(s) recovered from the issuer's own "
                                       f"filing; extension namespaces present: {ext}")
    return n



# ------------------------------------------------------------------ the zero proof
# "Stale" and "zero" look identical from outside: a company that paid off its debt stops
# reporting the tag, exactly like a company that retagged it. We were printing STALE for
# both, and excluding the concept from every derived value — which understates leverage in
# the second case and is simply noise in the first.
#
# The balance sheet itself settles it, and this is the footing test the COO did by hand for
# ARI generalised: if ASSETS - EQUITY already equals STATED LIABILITIES, then every
# liability is accounted for by the lines we CAN see, so the one we cannot see is zero.
# If it does NOT balance, the gap IS the liability we are missing, and the flag must stay
# and say how big it is.
#
# Deliberately restricted to LIABILITY concepts. For an asset line the identity proves
# nothing — a missing goodwill just means it sits inside "other assets", and asserting
# zero there would understate the asset side. Understating our own net cash is the safe
# direction; understating debt is the direction that has already cost us twice.
ZERO_PROVABLE = ("debt_lt", "debt_current")

# EXHAUSTIVENESS — the second half of the zero-proof standard (pm-023/fincard.py-024,
# 2026-08-20). Completeness (the footing identity above) is NECESSARY but not sufficient:
# TLS's finance leases sat INSIDE total_liabilities, so the balance sheet foots cleanly
# without them and the identity alone still blesses a wrong zero. This regex asks a second,
# independent question of the SAME companyfacts blob already in memory (no extra HTTP call):
# does the issuer report ANY debt-like concept, non-dimensional, at the balance-sheet date,
# that our own tag maps never looked for? A hit means "you may not print PROVEN," never
# "here is the debt figure" — DebtInstrumentCarryingAmount/SeniorNotes/UnsecuredDebt/
# SecuredDebt are Note-level disclosure concepts that prove debt exists without giving the
# balance-sheet current/noncurrent split (WELL: debt_lt already correct, only debt_current
# open). Measured against the PM's 56-card probe (2026-08-20_pm_zeroproof_scan.py): 30 clean,
# 25 MISS, 1 mapped-only.
DEBT_LIKE_PATTERN = re.compile(
    r"(LongTermDebt|DebtCurrent|DebtNoncurrent|NotesPayable|LoansPayable|"
    r"FinanceLeaseLiability|CapitalLeaseObligation|ConvertibleNotesPayable|"
    r"ConvertibleDebt|LineOfCredit|SecuredDebt|UnsecuredDebt|SeniorNotes|"
    r"DebtInstrumentCarryingAmount|OtherBorrowings|ShortTermBorrowings|"
    r"BorrowingsUnder|BankOverdrafts|SubordinatedDebt|MortgageLoans)")
# concepts that match the pattern above by substring but are not a balance-sheet carrying
# liability. "IssuanceCosts" added here 2026-08-20: DebtIssuanceCostsLineOfCreditArrange-
# mentsNet is a CONTRA-ASSET (RRGB, confirmed false positive in the PM's own probe), not a
# liability — TARS carries the same concept alongside a real one, so this must be excluded
# rather than the whole pattern narrowed. Deliberately does NOT skip "Term" — that would
# also skip every LongTermDebt* tag, which is the concept this check exists to see.
DEBT_LIKE_SKIP = re.compile(
    r"(FairValue|InterestRate|Maturity|Percentage|Weighted|Number|"
    r"RightOfUseAsset|Payments|Proceeds|Repayments|Expense|Amortization|"
    r"Gain|Loss|Extinguish|Covenant|Remaining|Undiscounted|Description|"
    r"IssuanceCosts)")


_DEBT_TAG_MAP_CONCEPTS = set(INSTANT["debt_lt"]) | set(INSTANT["debt_current"])


def _debt_like_hits(gaap, asof, exclude=_DEBT_TAG_MAP_CONCEPTS):
    """Any non-dimensional, instant (not duration), nonzero USD fact at the
    balance-sheet date under a concept name that looks like a liability our own debt
    tag maps do not resolve. Returns a list of (concept, value) pairs, largest first.

    `exclude` defaults to every tag already IN our own debt_lt/debt_current alternates
    (e.g. LongTermDebt) — a concept already used to resolve the OTHER debt field on this
    same card is not an unmapped hit. Without this, MBGL's debt_lt (LongTermDebt,
    correctly resolved) was reported as an 'unmapped debt-like concept' when checking
    whether debt_current could be zero-proved, blocking a correct zero on a HELD name
    (caught in the fincard.py-024 blast-radius review, 2026-08-20)."""
    hits = []
    for concept, blob in gaap.items():
        if concept in exclude:
            continue
        if not DEBT_LIKE_PATTERN.search(concept) or DEBT_LIKE_SKIP.search(concept):
            continue
        for r in blob.get("units", {}).get("USD", []):
            if r.get("end") == asof and r.get("val") and not r.get("start"):
                hits.append((concept, r["val"]))
                break
    hits.sort(key=lambda h: -abs(h[1]))
    return hits


# noncontrolling-interest / mezzanine equity carried OUTSIDE parent-only StockholdersEquity
# but INSIDE the balance-sheet identity (assets = liabilities + NCI + temporary equity +
# parent equity). Fetched ONLY for the footing check below — never allowed to touch F["equity"],
# which must stay parent-only (same reason ProfitLoss stays a net_income fallback, never first:
# ROE/BVPS/price-to-book are shareholder-facing and NCI is not the shareholders' equity).
#
# Measured 2026-08-18 across 15 "BALANCE SHEET DOES NOT FOOT" flags: the gap matched this
# figure to the dollar for L (917.0M), DAN (63.0M), WBD (1,157.0M), GETY (48.244M),
# MTX (31.9M), HGV (156.0M), MAC (80.275M), QVCG (74.0M), SXC (27.9M), HUT (311.410M),
# LB (476.275M), ARES (4,634.2M, 0.1% residual), HY (20.0M, NCI + redeemable NCI both
# needed), FCELB (68.939M, NCI + temporary equity both needed) — every REIT/insurer/holdco
# with joint-venture or OP-unit noncontrolling interests, or a redeemable-preferred mezzanine
# line, was flagging a false "does not foot" because the identity was tested against
# shareholders' equity alone instead of total equity.
MEZZANINE_TAGS = ("MinorityInterest", "TemporaryEquityCarryingAmountAttributableToParent",
                  "RedeemableNoncontrollingInterestEquityCarryingAmount",
                  "TemporaryEquityCarryingAmountIncludingPortionAttributableToNoncontrollingInterests")
# added 2026-08-20 (quality queue CMTL/ATNI footing breaks): the "Including..." variant is
# used when a filer reports temporary equity WITHOUT splitting out the NCI portion the way
# TemporaryEquityCarryingAmountAttributableToParent implies a split exists. Matched to the
# dollar at each issuer's own balance-sheet date: CMTL 210,783,000 (closes a 32.9% gap
# exactly), ATNI 97,393,000 on top of its already-summed MinorityInterest 120,524,000
# (120,524,000 + 97,393,000 = 217,917,000, the exact reported 17.0% gap).


# RMR: MinorityInterest (174,376,000 at 2026-06-30) is already the reported "Total
# noncontrolling interests" line on the face of the balance sheet — the sum of "Noncontrolling
# interest in The RMR Group LLC" (173,275,000, the redeemable Class A Units ABP Trust holds)
# and "Noncontrolling interest in other consolidated entities" (1,101,000), both presented
# INSIDE total equity, not as mezzanine between liabilities and equity. RedeemableNon-
# controllingInterestEquityCarryingAmount (173,275,000, exact match to the "in RMR LLC" sub-
# line) is a disclosure-only re-tag of a COMPONENT already inside MinorityInterest, not an
# additional instrument — summing both (as the U/Unity dedup only catches when the values are
# IDENTICAL) double-counted by 173,275,000, turning a footing identity that closes exactly
# (315,014,000 liabilities + 398,562,000 total-equity-incl-NCI = 713,576,000 assets, verified
# against the 10-Q's own subtotal lines) into a manufactured 122% "gap" (fincard.py-096,
# 2026-09-03). Scoped per-ticker, not a MEZZANINE_TAGS change: the ATNI precedent this
# function documents (MinorityInterest 120,524,000 + TemporaryEquity...Including...
# 97,393,000 = 217,917,000, genuinely additive) uses a DIFFERENT tag pairing and a smaller-
# than-MinorityInterest redeemable figure too, so a magnitude heuristic would have silently
# broken ATNI to fix RMR.
MEZZANINE_EXCLUDE = {
    "RMR": {"RedeemableNoncontrollingInterestEquityCarryingAmount"},
}

# Per-ticker FLOW tag SKIP — same shape as MEZZANINE_EXCLUDE above, for a wrong-concept
# pick rows_for's freshness tiebreak cannot see because both tags file the SAME period end.
# XPOF's us-gaap:Revenues fact ($2,703,000 for Q2 2026, $4,865,000 H1) matches NONE of the
# 10-Q's own revenue lines (Franchise 43,991 + Equipment 7,058 + Merchandise 542 + Franchise
# marketing fund 8,733 + Other service 5,644 = Total revenue, net 65,968, all in thousands,
# filed 2026-08-07) — it is some other, uncertain concept the filer also tagged Revenues
# under a dimension companyfacts drops, leaving only this small non-dimensional remainder
# visible. RevenueFromContractWithCustomerExcludingAssessedTax ($65,968,000) ties to the
# filed "Total revenue, net" line to the dollar for both Q2 and H1 2026. Confirmed via
# fincard-147 (numbers, 2026-09-08): pulled XPOF's companyfacts directly, both tags carry
# the same 2026-06-30 period end so rows_for's recency tiebreak picks whichever is first in
# FLOW["revenue"] — Revenues — regardless of which one is actually the total.
#
# VRRM's us-gaap:Revenues fact ($25,831,000 for Q2 2026, $53,146,000 H1) matches neither the
# "Service revenue" line (246,710) nor "Product sales" (16,881) nor "Total revenue" (263,591,
# all in thousands, EX-99.1 filed 2026-08-05) — same drop-dimensional-remainder mechanism as
# XPOF above, a different small leftover concept. RevenueFromContractWithCustomerExcluding-
# AssessedTax ($263,591,000) ties to the filed "Total revenue" line to the dollar, and its
# segment sum (Commercial 115.1M + Government 128.5M + Parking 20.0M = 263.6M) confirms it.
# Both tags carry the same 2026-06-30 period end, so the same tiebreak-picks-list-order bug
# applies (numbers, 2026-09-19, ask fincard.py-238).
FLOW_TAG_EXCLUDE = {
    "XPOF": {"revenue": {"Revenues"}},
    "VRRM": {"revenue": {"Revenues"}},
}

MANUAL_OVERRIDES_FILE = ENGINE / "valuation" / "manual_overrides.json"


def _manual_for(tk):
    """MANUAL entries for tk: the hardcoded, curated dict above plus the JSON file the
    `fincard.py manual` CLI subcommand writes (fincard.py-195 — a PM correction becomes a
    scripted JSON write instead of a hand-edit to this 2,900-line module). Same fields,
    same MANUAL contract: verbatim quote, document named, PM-verified. A JSON entry wins
    over a hardcoded one for the same ticker+field, since it is the more recently keyed one;
    in practice a field is keyed one place or the other, never both.
    """
    out = dict(MANUAL.get(tk.upper()) or {})
    if MANUAL_OVERRIDES_FILE.exists():
        try:
            data = json.loads(MANUAL_OVERRIDES_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            data = {}
        out.update(data.get(tk.upper()) or {})
    return out


# Temporary equity an issuer discloses on the FACE of its own balance sheet but tags under
# a namespace none of MEZZANINE_TAGS or the NCI-backout (StockholdersEquityIncludingPortion...
# / PartnersCapitalIncludingPortion...) can see — same "companyfacts drops the extension
# namespace" shape as ONTO's debt_lt and ARES's NCI, just landing on temporary equity
# instead. DYNR's "TEMPORARY EQUITY" section (Series C + Series D Senior Convertible
# Preferred, redeemable, carried OUTSIDE both total_liabilities and StockholdersEquity) has
# no dollar-valued XBRL tag in companyfacts at all — only TemporaryEquitySharesOutstanding
# (a share count) survives the API; the two dollar lines never appear under ANY tag,
# confirmed by grepping every companyfacts value for 4,337,480 / 1,520,000 (fincard.py-126,
# 2026-09-04: 10.2% "BALANCE SHEET DOES NOT FOOT" gap, exact dollar match to the printed
# TEMPORARY EQUITY subtotal). Same MANUAL contract as MANUAL below: PM-verified, quoted,
# applied only where the standard scan finds nothing at this issuer's own balance-sheet date.
MEZZANINE_MANUAL = {
    "DYNR": {
        "value": 5_857_480, "asof": "2026-06-30",
        "quote": "TEMPORARY EQUITY (Note 10) ... Series C Senior Convertible Preferred Stock "
                 "... 4,337,480 ... Series D Senior Convertible Preferred Stock ... 1,520,000",
        "doc": "10-Q filed 2026-08-18 (period 2026-06-30) — condensed consolidated balance sheet",
        "entered": "2026-09-04",
    },
}


_NCI_INCLUSIVE_EQUITY_TAGS = ("StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
                              "PartnersCapitalIncludingPortionAttributableToNoncontrollingInterest")


def _mezzanine_equity(gaap, asof, parent_eq, ticker=None, eq_tag=None):
    """Sum of NCI/temporary-equity concepts reported AT the balance-sheet date. Read from
    the ALREADY-FETCHED companyfacts blob, not a fresh companyconcept call: the per-tag
    companyconcept endpoint served an empty units.USD for WELL's MinorityInterest (939.184M
    at 2026-03-31) while the very same figure sat right there in bulk companyfacts —
    an SEC API inconsistency, not a data gap (2026-08-18). Returns None (not 0) when
    nothing is found, so the caller can tell 'no mezzanine equity' from 'not present'.

    SWRD (numbers, 2026-09-19, quality.py fincard-flag:SWRD:BALANCE SHEET DOES NOT FOOT):
    no plain StockholdersEquity tag exists, so F["equity"] falls back to ...Including-
    PortionAttributableToNoncontrollingInterest (29,464,000) — which, unlike the usual
    parent-only case this function is built for, ALREADY contains MinorityInterest
    (27,452,000). Summing MinorityInterest again on top double-counted it, overshooting
    the identity by exactly 27,452,000 (a 25.3% "gap" the wrong direction) where the true
    gap was RedeemableNoncontrollingInterestEquityCarryingAmount alone (8,462,000, genuine
    mezzanine — never inside ANY stockholders'-equity tag, parent-only or NCI-inclusive,
    so it is never double-counted). eq_tag tells this function which case it is in."""
    # eq already contains MinorityInterest when it came off an "Including NCI" tag — treat
    # it as already-accounted, same as a genuine MinorityInterest hit below, so the
    # not-got_minority NCI-backout fallback correctly no-ops (incl - parent_eq == 0, same
    # tag/asof) instead of being skipped into a redundant refetch.
    total, found, got_minority = 0.0, False, eq_tag in _NCI_INCLUSIVE_EQUITY_TAGS
    seen_vals = set()
    exclude = set(MEZZANINE_EXCLUDE.get((ticker or "").upper(), ()))
    if eq_tag in _NCI_INCLUSIVE_EQUITY_TAGS:
        exclude.add("MinorityInterest")
    for tag in MEZZANINE_TAGS:
        if tag in exclude:
            continue
        rows = [r for r in gaap.get(tag, {}).get("units", {}).get("USD", [])
                if r.get("end") == asof and r.get("val") is not None]
        if rows:
            val = max(rows, key=lambda r: r.get("filed") or "")["val"]
            found = True
            if tag == "MinorityInterest":
                got_minority = True
            # Some issuers tag the SAME reported line under two MEZZANINE_TAGS concepts —
            # U (Unity Software): RedeemableNoncontrollingInterestEquityCarryingAmount and
            # TemporaryEquityCarryingAmountIncludingPortionAttributableToNoncontrollingInterests
            # both read 266,727,000 at 2026-06-30, the SAME redeemable-NCI line disclosed
            # twice for taxonomy reasons, not two components. Summing both overshot the
            # footing identity by exactly that 266.7M (quality.py-043, 2026-08-25). Dedupe
            # by exact value match at this date rather than by tag identity — CMTL/ATNI's
            # genuinely additive pair (120,524,000 + 97,393,000, distinct values) is untouched.
            if val in seen_vals:
                continue
            seen_vals.add(val)
            total += val
    if not got_minority:
        # ARES: 732 facts live under its own `ares:` extension namespace (companyfacts
        # drops it) and NCI never gets its own us-gaap MinorityInterest tag — only the
        # COMBINED total. Where that happens, back the NCI portion out of the combined
        # tag instead of losing it: NCI = (parent + NCI) - parent.
        rows = [r for r in gaap.get("StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest", {})
                .get("units", {}).get("USD", [])
                if r.get("end") == asof and r.get("val") is not None]
        if not rows:
            # Partnership form has no "stockholders'" equity at all — KRP (Kimbell Royalty
            # Partners LP) reports zero rows under the StockholdersEquity tag above, so the
            # NCI backout silently did nothing; PartnersCapitalIncludingPortionAttributable-
            # ToNoncontrollingInterest is the LP-form equivalent combined tag (quality.py-043,
            # 2026-08-25: KRP 669,545,000 combined - 575,851,000 parent-only PartnersCapital
            # = 93,694,000 NCI, closing the remaining footing gap to the dollar).
            rows = [r for r in gaap.get("PartnersCapitalIncludingPortionAttributableToNoncontrollingInterest", {})
                    .get("units", {}).get("USD", [])
                    if r.get("end") == asof and r.get("val") is not None]
        if rows:
            incl = max(rows, key=lambda r: r.get("filed") or "")["val"]
            total += incl - parent_eq
            found = True
    if not found:
        man = MEZZANINE_MANUAL.get((ticker or "").upper())
        if man and man["asof"] == asof:
            total, found = total + man["value"], True
    return total if found else None


def _nci_earnings_evidence(gaap, asof):
    """A sentence naming INDEPENDENT evidence of noncontrolling interest in the period ending
    at the balance-sheet date, else None (fincard.py-252, COO 2026-09-19).

    The footing gap alone cannot tell NCI from a claim ahead of common: parent-only equity
    that omits an NCI and a balance sheet that omits a mezzanine preferred both leave assets
    minus equity ABOVE stated liabilities, same sign, same shape. The income statement can:
    ProfitLoss (consolidated) differs from NetIncomeLoss (parent) only by the NCI's share, and
    NetIncomeLossAttributableToNoncontrollingInterest is that share directly. KNTK: ProfitLoss
    117,988,000 vs NetIncomeLoss 47,872,000 (six months to 2026-06-30) — an Up-C whose 4.10B
    gap is the NCI. WEST fails the same identity by 273,330,000, and ProfitLoss ==
    NetIncomeLoss there: the gap is its Series A Convertible Preferred in mezzanine (10-Q
    2026-06-30, to the dollar), a real senior claim — an evidence test built on the gap's
    sign would have called that NCI and dropped the claim from the reader's view."""
    def at_end(tag):
        return {(r.get("start"), r["end"]): r["val"]
                for r in sorted(gaap.get(tag, {}).get("units", {}).get("USD", []),
                                key=lambda r: r.get("filed") or "")
                if r.get("end") == asof and r.get("start") and r.get("val") is not None}
    share = at_end("NetIncomeLossAttributableToNoncontrollingInterest")
    for (st, en), v in sorted(share.items()):
        if v:
            return (f"NetIncomeLossAttributableToNoncontrollingInterest {v:,.0f} "
                    f"({st}..{en})")
    pl, ni = at_end("ProfitLoss"), at_end("NetIncomeLoss")
    for k in sorted(set(pl) & set(ni)):
        a, b = pl[k], ni[k]
        if a != b and abs(a - b) > 0.05 * max(abs(a), abs(b)):
            return (f"ProfitLoss (consolidated) {a:,.0f} vs NetIncomeLoss (parent) "
                    f"{b:,.0f} ({k[0]}..{k[1]})")
    return None


def _foot_check(card, F, gaap, tol=0.01, flag=True):
    """Does the balance sheet foot? Runs on EVERY card, always.

    This logic used to live only inside _zero_proof, which only runs when some concept is
    missing or stale — so a card with every concept PRESENT but one of them WRONG was never
    checked at all. That is how GEL shipped on 2026-08-18 carrying equity of $127,680,000
    against $5.41B of assets and $4.96B of liabilities (the identity implies ~$452.8M; the
    card had grabbed a component of an MLP's partners' capital rather than the total) with
    ZERO flags on it. sweepcheck caught it from outside the card; the card itself was silent,
    and a silent card is what the PM underwrites from.

    Returns (foots, implied, gap, err, equity_used, mezz_used) — equity_used may include
    mezzanine; mezz_used is the dollar amount of NCI/temporary equity added on top of
    parent-only StockholdersEquity to make it foot (0.0 if none was needed). Callers that
    want to show their work — e.g. the zero-proof note, so "equity -8,126,000" doesn't read
    as an unexplained plug — recover parent-only equity as `equity_used - mezz_used`.
    `flag=False` lets a caller reuse the arithmetic without double-flagging."""
    ta = (F.get("total_assets") or {}).get("value")
    eq = (F.get("equity") or {}).get("value")
    tl_fig = F.get("total_liabilities") or {}
    tl = tl_fig.get("value")
    asof = (F.get("total_assets") or {}).get("asof")
    if not (ta and eq and tl) or ta - eq <= 0:
        return None, None, None, None, eq, 0.0
    if tl_fig.get("STALE"):
        # total_liabilities is itself a retired/stale tag (FLS: last filed 2014-12-31,
        # 4199d behind) — testing the identity against a number the card already
        # quarantined produces a bogus gap, not a real footing defect. That STALE flag
        # already tells the reader "excluded from derived values"; a second, contradictory
        # "does not foot" flag built on the same excluded number is noise, not signal.
        return None, None, None, None, eq, 0.0
    implied = ta - eq
    gap = implied - tl
    err = abs(gap) / implied
    if err > tol:
        mezz = _mezzanine_equity(gaap, asof, eq, ticker=card.get("ticker"),
                                 eq_tag=(F.get("equity") or {}).get("tag"))
        if mezz:
            implied2 = ta - (eq + mezz)
            gap2 = implied2 - tl
            err2 = abs(gap2) / implied2 if implied2 else err
            if err2 <= tol:
                card.setdefault("_doc_footing",
                    f"balance sheet foots once {mezz:,.0f} of noncontrolling/temporary "
                    f"equity (outside parent-only StockholdersEquity) is added back — "
                    f"see MEZZANINE_TAGS in fincard.py")
                implied, gap, err = implied2, gap2, err2
                eq = eq + mezz  # for the zero-proof note below: total equity, not parent-only
                return True, implied, gap, err, eq, mezz
            else:
                flag and card["flags"].append(
                    f"BALANCE SHEET DOES NOT FOOT: assets - equity = {implied:,.0f} but "
                    f"stated liabilities = {tl:,.0f}, a gap of {gap:,.0f} ({err * 100:.1f}%) "
                    f"— even after adding {mezz:,.0f} of noncontrolling/temporary equity "
                    f"(still {gap2:,.0f} / {err2 * 100:.1f}% short). That residual is claims "
                    f"ahead of common we cannot see — liabilities, or temporary equity (a "
                    f"redeemable preferred) carried under no us-gaap tag — net cash and EV "
                    f"are understated by roughly that much. Do not treat this card's "
                    f"leverage as known.")
                return False, implied, gap, err, eq, mezz
        else:
            # The statement does not foot. Do not assert anything — quantify what is missing,
            # which is far more useful than "stale" and is the ARI/HUT signature.
            # fincard.py-252: the gap's reading depends on evidence the gap cannot supply.
            # With independent NCI evidence (and a parent-only equity tag, so the NCI is
            # genuinely outside it) the gap is most likely the NCI — not a claim, so net
            # cash and EV are NOT understated. Without it, the gap is a claim ahead of
            # common: a liability, or temporary equity (a mezzanine preferred — WEST, PROP;
            # SPAC redeemable shares — IPCXU) that no us-gaap tag in companyfacts carries.
            _nci = (_nci_earnings_evidence(gaap, asof) if gap > 0 and
                    (F.get("equity") or {}).get("tag") not in _NCI_INCLUSIVE_EQUITY_TAGS
                    else None)
            if _nci:
                flag and card["flags"].append(
                    f"BALANCE SHEET DOES NOT FOOT: assets - equity = {implied:,.0f} but "
                    f"stated liabilities = {tl:,.0f}, an UNEXPLAINED GAP of {gap:,.0f} "
                    f"({err * 100:.1f}%) — most likely noncontrolling interest with no "
                    f"dollar-valued us-gaap tag in companyfacts: the card's equity is "
                    f"parent-only and {_nci}. NCI is not a claim on the cash, so net cash "
                    f"and EV are not understated by it; leverage is UNCONFIRMED, not hidden "
                    f"— confirm the NCI line on the filed balance sheet before quoting it "
                    f"(fincard.py-252).")
            else:
                flag and card["flags"].append(
                    f"BALANCE SHEET DOES NOT FOOT: assets - equity = {implied:,.0f} but "
                    f"stated liabilities = {tl:,.0f}, a gap of {gap:,.0f} ({err * 100:.1f}%). "
                    f"No noncontrolling interest shows in the period's earnings, so that gap "
                    f"is claims ahead of common we cannot see — liabilities, or temporary "
                    f"equity (a redeemable preferred, SPAC redeemable shares) carried under "
                    f"no us-gaap tag — and net cash and EV are understated by roughly that "
                    f"much. Do not treat this card's leverage as known.")
            return False, implied, gap, err, eq, 0.0
    return True, implied, gap, err, eq, 0.0


def _rescue_ran(card):
    """False when this build's filing rescue could not read the issuer's filing — the only
    reader of extension-tagged concepts, so without it EXHAUSTIVENESS cannot be claimed."""
    return not any(str(f).startswith(("filing-rescue unavailable", "filing-rescue failed"))
                   for f in card.get("flags") or [])


def _zero_proof(card, F, names, gaap, tol=0.01):
    """Turn 'stale, unknown' into 'zero, proven' where BOTH halves of the standard hold
    (pm-023/fincard.py-024, 2026-08-20): (1) COMPLETENESS — the balance sheet foots
    without the missing concept (_foot_check's arithmetic); (2) EXHAUSTIVENESS — no
    debt-like concept anywhere in the issuer's own companyfacts carries a nonzero value
    at the balance-sheet date that our tag maps did not already look for
    (_debt_like_hits). Condition (1) alone is not enough: TLS's finance leases sat
    INSIDE total_liabilities, so the identity closed cleanly while still blessing a
    zero that was wrong by 6,649,000. Failing either condition leaves the concept
    UNKNOWN and flagged — never a silent zero, never the word PROVEN.

    The note SHOWS the equity figure's components rather than printing one number labeled
    "equity" — a card whose mezzanine-adjusted equity coincidentally reads like assets minus
    liabilities is not a plug, but printing only the combined figure makes it look like one.
    fincard.py-013 (2026-08-19) diagnosed KPLT's "-8,126,000" as circular/back-solved because
    the note didn't disclose it was parent equity -36,035,000 + 27,909,000 of independently-
    reported temporary equity — both figures are real XBRL facts, neither derived from
    assets or liabilities. Spelling out the components here is the fix: the arithmetic was
    always sound, the note just didn't show its work."""
    foots, implied, gap, err, eq, mezz = _foot_check(card, F, gaap, tol, flag=False)
    if not foots:
        return []
    ta = (F.get("total_assets") or {}).get("value")
    tl = (F.get("total_liabilities") or {}).get("value")
    asof = (F.get("total_assets") or {}).get("asof")
    wanted = [n for n in names if n in ZERO_PROVABLE]
    if not wanted:
        return []
    hits = _debt_like_hits(gaap, asof)
    if hits:
        hit_str = "; ".join(f"{c}={v:,.0f}" for c, v in hits[:4])
        issuer = card.get("ticker") or "the issuer"
        for n in wanted:
            card["flags"].append(
                f"{n}: UNKNOWN, not zero — the balance sheet foots without it, but {issuer} "
                f"reports {hit_str} at {asof}, a debt-like concept our tag map does not "
                f"resolve into debt_lt/debt_current. A hit proves debt exists; it does not "
                f"say which line it belongs on, so the concept is left UNKNOWN rather than "
                f"guessed. Leverage not known — do not treat net_cash/EV as reliable "
                f"(fincard.py-024).")
        return []
    if mezz:
        parent_eq = eq - mezz
        eq_note = (f"parent equity {parent_eq:,.0f} + {mezz:,.0f} of noncontrolling/"
                   f"temporary equity (both independently reported, not derived from "
                   f"assets or liabilities) = {eq:,.0f} total equity")
    else:
        eq_note = f"equity {eq:,.0f}"
    proven = []
    for n in wanted:
        F[n] = {"value": 0.0, "unit": "USD", "asof": asof, "tag": None,
                "source": "zero-proved",
                "note": (f"ZERO, CHECKED (both conditions of the fincard.py-024 standard): "
                         f"(1) COMPLETENESS — total assets {ta:,.0f} - ({eq_note}) = "
                         f"{implied:,.0f}, matching stated total liabilities {tl:,.0f} to "
                         f"within {err * 100:.2f}%. (2) EXHAUSTIVENESS — no debt-like "
                         f"XBRL concept outside our own tag map reports a nonzero value at "
                         f"{asof}. Both checked, not inferred; treated as zero.")}
        card["flags"] = [f for f in card["flags"] if not f.startswith(f"{n}: ")]
        card.setdefault("zero_proved", []).append(
            {"concept": n, "identity_error_pct": round(err * 100, 3), "asof": asof})
        proven.append(n)
    return proven


# ------------------------------------------------------------------ basis change
# A reverse acquisition (or a de-SPAC, or a common-control combination) keeps the
# registrant's CIK but swaps the company behind it: the first filing after closing restates
# every prior period as the ACCOUNTING ACQUIRER's. companyfacts keeps both histories under
# one CIK, so a TTM built from it adds the old company's quarters to the new one's. HOS
# (memo fincard-reverse-acquisition-and-penny-warrants, 2026-12-16): Helix is the
# registrant, Legacy Hornbeck the accounting acquirer from 2026-09-01; TTM net income came
# out −172.2M = Helix FY25 − Hornbeck 9M25 + Helix H1-26 + Q3, a "Q4-2025" of −95.8M that
# no company ever reported. Reported 9M-2026 was −55.5M.
#
# The tell is in the XBRL itself, no text fetch needed: the restating filing prints the
# prior year-end balance sheet again, and its total assets no longer match what was
# originally filed for that date (HOS 2025-12-31: 2,615,904,000 in the FY25 10-K,
# 1,152,787,000 in the Q3-26 10-Q). A discontinued-operations reclass moves assets between
# lines but leaves the total alone, and error restatements are small, so a >20% change in
# a prior total is a change of company. On a hit only facts filed on or after the restating
# filing are read, so every figure is on the new basis even when that leaves no TTM yet.
BASIS_CHANGE_MIN = 0.20
BASIS_FLAG_DAYS = 450      # after this the old history has aged off every TTM anyway


def _basis_restatement(gaap, min_change=BASIS_CHANGE_MIN):
    """The newest periodic filing that restated a prior total-assets figure by more than
    `min_change`, as {filed, form, accn, period_end, original, original_filed, restated},
    or None. Compares each restatement to the FIRST periodic value filed for that date."""
    rows = [r for r in ((gaap.get("Assets") or {}).get("units") or {}).get("USD", [])
            if r.get("end") and r.get("val") and r.get("filed")
            and _form_rank(r.get("form")) == 0]
    by_end = {}
    for r in rows:
        by_end.setdefault(r["end"], []).append(r)
    hits = []
    for end, rs in by_end.items():
        rs.sort(key=lambda r: r["filed"])
        orig = rs[0]
        for r in rs[1:]:
            ratio = r["val"] / orig["val"]
            if any(abs(ratio * k - 1) < 0.02 for k in (1e-6, 1e-3, 1e3, 1e6)):
                continue    # a units typo (SHOE 2013: 433,602 then 433,602,000), not a new company
            if r["filed"] > orig["filed"] and abs(ratio - 1) > min_change:
                hits.append((r, orig))
                break
    if not hits:
        return None
    r, orig = max(hits, key=lambda h: h[0]["filed"])
    return {"filed": r["filed"], "form": r.get("form"), "accn": r.get("accn"),
            "period_end": r["end"], "concept": "Assets", "original": orig["val"],
            "original_filed": orig["filed"], "restated": r["val"]}


def _since_filed(ns_facts, cutoff):
    """A companyfacts namespace ({tag: {units: {unit: rows}}}) keeping only rows filed on
    or after `cutoff`. Tags left with no rows drop out, so a tag only the old company used
    cannot supply a figure."""
    out = {}
    for tag, body in (ns_facts or {}).items():
        units = {u: [r for r in rows if (r.get("filed") or "") >= cutoff]
                 for u, rows in (body.get("units") or {}).items()}
        units = {u: rows for u, rows in units.items() if rows}
        if units:
            out[tag] = {**body, "units": units}
    return out


# ------------------------------------------------------------------ penny warrants
# Warrants at a nominal strike (pre-funded warrants, HOS's Jones Act warrants at $0.00001)
# are shares in all but name: they sit in basic EPS and cost nothing to exercise, but the
# cover-page share count leaves them out. HOS's dei count 221,971,035 missed 103,637,456 of
# them, so market cap read $1.19B against $1.75B — the flattering direction. Two ways to
# find them in the issuer's own filing (companyfacts carries neither):
#   A. the filer's own total of common plus warrants (hos:CommonStockAndClassOfWarrant-
#      OrRightOutstanding = 325,608,491 at 2026-09-30), adopted as stated;
#   B. a warrant class whose exercise price is under PENNY_STRIKE, or whose member is
#      named pre-funded, and the count tagged for that same class.
# Adopting a count that is too high can only make the stock look dearer, the safe side.
PENNY_STRIKE = 0.01
_WARRANT_PRICE_TAGS = ("ClassOfWarrantOrRightExercisePriceOfWarrantsOrRights1",
                       "ClassOfWarrantOrRightExercisePriceOfWarrantsOrRights")
_WARRANT_OUT_TAG = "ClassOfWarrantOrRightOutstanding"
_WARRANT_CALLED_TAG = "ClassOfWarrantOrRightNumberOfSecuritiesCalledByWarrantsOrRights"
_COMBINED_VETO = ("exercis", "weighted", "issuable", "antidilut", "excluded", "price",
                  "ratio", "authorized", "reserved")


def _combined_count_tag(tag):
    t = tag.lower()
    return ("warrant" in t and "outstanding" in t
            and ("commonstock" in t or "sharesoutstanding" in t)
            and not any(v in t for v in _COMBINED_VETO))


def _penny_warrant_shares(fs, shares_out, bs_date):
    """(economic share count, detail) from a filing's facts, or (None, reason-or-None).
    Only facts dated within 45 days before the balance sheet or later are read."""
    if not shares_out or not bs_date:
        return None, None

    def near(f):
        return bool(f.get("instant")) and _days(f["instant"], bs_date) <= 45

    # A. the filer's own common-plus-warrants total
    tot = [f for f in fs if f.get("number") and not f.get("dimensional") and near(f)
           and "share" in (f.get("unit") or "").lower() and _combined_count_tag(f["tag"])
           and shares_out < f["number"] <= 3 * shares_out]
    if tot:
        newest = max(f["instant"] for f in tot)
        at = [f for f in tot if f["instant"] == newest]
        vals = sorted({f["number"] for f in at})
        if len(vals) > 1:
            return None, (f"AMBIGUOUS — {len(vals)} common-plus-warrant totals at {newest} "
                          f"({', '.join(f'{v:,.0f}' for v in vals)})")
        f = at[0]
        return int(vals[0]), {"method": "filer total", "tag": f"{f['ns']}:{f['tag']}",
                              "asof": newest, "warrant_shares": int(vals[0] - shares_out)}

    # B. penny or pre-funded classes, paired with their count by the class's members
    penny = {}
    for f in fs:
        m = tuple(f.get("members") or ())
        if not m:
            continue
        if f["tag"] in _WARRANT_PRICE_TAGS and f.get("number") is not None:
            penny.setdefault(m, []).append(f["number"])
        elif any("prefunded" in x.lower().replace("-", "").replace("_", "") for x in m):
            penny.setdefault(m, [])
    classes, seen_vals = [], set()
    for m, prices in penny.items():
        if prices and max(prices) >= PENNY_STRIKE:
            continue

        def newest(tag):
            c = [f for f in fs if f["tag"] == tag and tuple(f.get("members") or ()) == m
                 and f.get("number") and near(f)]
            return max(c, key=lambda f: f["instant"])["number"] if c else None
        n_out, n_called = newest(_WARRANT_OUT_TAG), newest(_WARRANT_CALLED_TAG)
        if n_called and n_called >= 1000:
            sh = n_called                      # the class's total underlying shares
        elif n_out:
            sh = n_out * (n_called if n_called else 1)   # a small 'called' is per warrant
        else:
            continue
        if sh in seen_vals:                    # one class tagged under two member sets
            continue
        seen_vals.add(sh)
        classes.append({"members": list(m), "shares": int(sh),
                        "strike": min(prices) if prices else "pre-funded (no price tagged)"})
    if not classes:
        return None, None
    extra = sum(c["shares"] for c in classes)
    if extra > 3 * shares_out:
        return None, (f"IMPLAUSIBLE — {extra:,.0f} penny-warrant shares against "
                      f"{shares_out:,.0f} outstanding")
    return int(shares_out + extra), {"method": "penny classes", "classes": classes,
                                     "warrant_shares": int(extra)}


def _penny_gate(gaap, basis, shares_out, bs_date):
    """Is the filing worth fetching for warrants? Yes after a basis change, when the issuer
    tags warrants at all in the last ~400 days, or when basic weighted shares already run
    above the cover count (penny warrants sit in basic EPS)."""
    if basis:
        return True
    for tag, body in gaap.items():
        if tag.startswith("ClassOfWarrantOrRight") or \
                tag == "IncrementalCommonSharesAttributableToCallOptionsAndWarrants":
            for rows in (body.get("units") or {}).values():
                if any(r.get("end") and _days(r["end"], bs_date) <= 400 for r in rows):
                    return True
    basic = [r for r in ((gaap.get("WeightedAverageNumberOfSharesOutstandingBasic") or {})
                         .get("units") or {}).get("shares", [])
             if r.get("start") and r.get("end") and 75 <= _days(r["start"], r["end"]) <= 100]
    if basic and shares_out:
        b = max(basic, key=lambda r: (r["end"], r.get("filed") or ""))
        if _days(b["end"], bs_date) <= 120 and b["val"] > shares_out * 1.02:
            return True
    return False


def _latest_filing_facts(cik):
    """(accession, form, filed, facts) of the latest 10-Q/10-K instance."""
    import sys as _s, pathlib as _p
    _s.path.insert(0, str(_p.Path(__file__).resolve().parent))
    import xbrlfacts as X
    acc, form, fdate, _doc = X.latest_filing(cik)
    if not acc:
        return None, None, None, []
    return acc, form, fdate, X.facts(cik, acc)


def build(tk, cik_override=None):
    tk = tk.upper()
    cik = resolve_cik(tk, cik_override)
    cf = _get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json")
    gaap = cf.get("facts", {}).get("us-gaap", {})
    dei = cf.get("facts", {}).get("dei", {})
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    card = {"ticker": tk, "cik": cik, "entity": cf.get("entityName"), "built": now,
            "_doc": "PURE CODE from SEC XBRL + live quote. figures carry tag/period/filed; "
                    "derived carry formulas; series carry history for custom coded expressions "
                    "(query.py). Finnhub appears ONLY in cross_checks. Flags are part of the "
                    "number. Valuation grid is MECHANICAL — a ruler, never a thesis.",
            "figures": {}, "series": {}, "derived": {}, "valuation": {},
            "cross_checks": {}, "flags": []}
    F, S = card["figures"], card["series"]

    # BASIS CHANGE (reverse acquisition, de-SPAC, common-control combination): read only
    # what was filed on the new company's basis. See _basis_restatement.
    basis = _basis_restatement(gaap)
    if basis:
        card["basis_change"] = basis
        gaap, dei = _since_filed(gaap, basis["filed"]), _since_filed(dei, basis["filed"])
        if _days(basis["filed"], now[:10]) <= BASIS_FLAG_DAYS:
            card["flags"].append(
                f"BASIS CHANGE: the {basis['form']} filed {basis['filed']} restated total assets "
                f"at {basis['period_end']} from {basis['original']:,.0f} (as first filed "
                f"{basis['original_filed']}) to {basis['restated']:,.0f} — "
                + ("an amended filing, so most likely a large restatement of error"
                   if (basis.get("form") or "").endswith("/A") else
                   "most likely a different company behind the same CIK (reverse acquisition, "
                   "de-SPAC or common-control merger)")
                + f"; either way the earlier filings are on another basis. Only facts filed on or "
                f"after {basis['filed']} are read, so flows may be year-to-date rather than "
                f"TTM until the new company has a year of filings; no figure splices the two.")

    def rows_for(tagmap, name):
        """Pick the tag with the most RECENT data, not the first with any rows —
        issuers retire tags (TRIP's PaymentsToAcquirePropertyPlantAndEquipment ends
        2021; first-match served five-year-stale capex into FCF. Caught by fincheck
        2026-08-12)."""
        want_unit = FLOW_UNITS.get(name, "USD")
        skip = FLOW_TAG_EXCLUDE.get(tk, {}).get(name, ())
        best, found = (None, [], ""), []
        for tag in tagmap[name]:
            if tag in skip:
                continue
            units = gaap.get(tag, {}).get("units", {})
            rows = units.get(want_unit) or (units.get("shares") if want_unit == "shares" else None) or []
            if not rows:
                continue
            found.append((tag, rows))
            newest = max((r.get("end") or "" for r in rows), default="")
            if newest > best[2]:
                best = (tag, rows, newest)
        if name in FLOW_MERGE and best[0] and len(found) > 1:
            # gap-fill only: the freshest tag owns every period it reports; an
            # alternate tag may ONLY contribute periods that tag never filed
            seen = {(r.get("start"), r.get("end")) for r in best[1]}
            merged = list(best[1])
            for tag, rows in found:
                if tag == best[0]:
                    continue
                for r in rows:
                    if (r.get("start"), r.get("end")) not in seen:
                        seen.add((r.get("start"), r.get("end")))
                        merged.append(r)
            return best[0], merged
        return best[0], best[1]

    ttm_vals = {}
    for name in FLOW:
        tag, rows = rows_for(FLOW, name)
        if not rows:
            if name in ("revenue", "net_income", "cfo", "capex"):
                card["flags"].append(f"{name}: no XBRL tag found")
            continue
        avg = name in FLOW_AVG
        quarters, annuals, ytd = _pick_flow(rows, derive=name not in FLOW_NO_YTD_DIFF)
        val, period, endd, startd = _ttm(quarters, annuals, ytd, mode="avg" if avg else "sum")
        if val is None:
            continue
        F[name] = {"value": val, "unit": FLOW_UNITS.get(name, "USD"), "period": period,
                   "period_end": endd, "period_start": startd, "tag": tag,
                   "latest_quarter_end": quarters[0]["end"] if quarters else None}
        ttm_vals[name] = val
        pv, pp, pend = _prior_ttm(quarters, annuals, mode="avg" if avg else "sum")
        if pv is not None:
            F[name]["prior_period_value"], F[name]["prior_period"] = pv, pp
            F[name]["prior_period_end"] = pend
        S[name] = {"quarters": [{"end": q["end"], "value": q["value"],
                                 **({"derived": q["derived"]} if q.get("derived") else {})}
                                for q in quarters[:12]],
                   "annual": [{"end": a["end"], "value": a["value"]} for a in annuals[:8]]}

    # SOURCED OVERRIDES: some issuers report a line only in the printed statement.
    # LYFT's "Purchases of property and equipment and scooter fleet" is the standing
    # case — no us-gaap tag, and the CapitalizedComputerSoftwareAdditions proxy is 0,
    # so FCF silently fell back to CFO and printed 4.86x EV/FCF against a true 5.22x
    # (2026-08-14). A number that exists in a filing but not in XBRL must still be
    # allowed into the card, and must NEVER be mistakable for an XBRL figure:
    #   * applied ONLY where the XBRL pass produced nothing (a filing tag always wins)
    #   * every entry carries a verbatim quote + the document it came from
    #   * source is stamped MANUAL and a flag is raised on every card that uses one
    for name, ov in _manual_for(tk).items():
        if name not in FLOW:
            continue
        existing = F.get(name)
        # XBRL wins whenever it is AT LEAST AS FRESH as the manual figure — MANUAL exists
        # to beat a stale/absent XBRL pass, never to override a current tag. MDGL's cogs is
        # PRESENT in F (companyfacts served a genuine 2024-12-31 CostOfGoodsAndServicesSold
        # point) but that point is 546+ days stale because the fresher quarters are filed
        # only under a segment dimension companyfacts drops — "name in F" alone would have
        # skipped this override forever, so freshness (not mere presence) is the test.
        if existing and (existing.get("period_end") or "") >= (ov.get("period_end") or ""):
            continue
        F[name] = {"value": ov["value"], "unit": FLOW_UNITS.get(name, "USD"),
                   "period": ov["period"], "period_end": ov["period_end"],
                   "tag": "MANUAL (not read by the XBRL pass)", "source": "MANUAL — PM-verified",
                   "quote": ov["quote"], "doc": ov["doc"], "entered": ov["entered"],
                   "formula": ov.get("formula")}
        ttm_vals[name] = ov["value"]
        card["flags"].append(
            f"{name}: MANUAL figure — not read by the XBRL pass, keyed from the printed "
            f"statement ({ov['doc']}, entered {ov['entered']}). Quote on the figure. Derived "
            f"values built on it inherit this: verify the quote before quoting the derivation.")

    # DEPOSITORY TEST (fincard.py-072, PM decision 2026-08-28): tag presence, self-
    # contained in the XBRL pass, not an SIC lookup — CSBA (a bank holding co) tags
    # InterestAndDividendIncomeOperating; a thrift that reports interest expense on
    # deposits separately would tag InterestExpenseDeposits. Either is sufficient
    # evidence this issuer is a depository.
    _is_depository = bool((gaap.get("InterestAndDividendIncomeOperating", {})
                           .get("units", {}) or {}).get("USD")) \
        or bool((gaap.get("InterestExpenseDeposits", {})
                .get("units", {}) or {}).get("USD"))

    # CHAPTER 11 / REORG TEST (numbers, 2026-09-19, ask fincard.py-235): tag presence,
    # self-contained in the XBRL pass. LiabilitiesSubjectToCompromise is the ASC 852
    # concept a Chapter 11 debtor uses for pre-petition claims not yet resolved — QVCG's
    # 10-Q filed 2026-08-04 carries $5,093,000,000 of it at 2026-06-30 while debt_lt/
    # debt_current (which never look at this tag) read $0/$1,000,000, so net_cash printed
    # +$1,018,000,000 and EV -$219,501,645 against a balance sheet with $5.1B of unresolved
    # claims — the standard debt-derived figures are not wrong, they are UNDEFINED until
    # the plan of reorganization fixes what portion becomes cash-pay debt, equity, or a
    # discharge (QVCG's 8-K filed 2026-08-07 shows Takeback Notes/Loans issued at
    # emergence, but companyfacts has not yet served a post-emergence balance sheet).
    # 270-day freshness gate matches the STALE threshold used elsewhere in this file —
    # a resolved, years-old reorg must not permanently suppress a card.
    _reorg_rows = [r for r in (gaap.get("LiabilitiesSubjectToCompromise", {})
                                .get("units", {}) or {}).get("USD", [])
                   if r.get("val") and r.get("end")]
    _reorg_latest = max(_reorg_rows, key=lambda r: r["end"]) if _reorg_rows else None
    _is_reorg = bool(_reorg_latest and _reorg_latest["val"]
                      and _days(_reorg_latest["end"], now[:10]) <= 270)

    # BANK/THRIFT REVENUE BASIS (fincard.py-072, PM decision 2026-08-28): a depository
    # tags no Revenues/RevenueFromContractWithCustomer* concept at all, so the standard
    # revenue pass above found nothing. PM: use the NET basis, not gross — revenue =
    # net interest income + noninterest income. A depository's interest expense is its
    # cost of product, not a financing cost below the operating line, and net interest
    # income + noninterest income is the basis the issuer, the regulator, and the
    # efficiency ratio all use. Fall back to (gross interest income - interest expense)
    # + noninterest income when the net tag itself is absent — on CSBA those foot
    # exactly (1,524,112 - 586,554 = 937,558, both from the 10-Q for the quarter ended
    # 2026-06-30). Every such card is flagged: NOT comparable to a non-financial top
    # line — gross was 1.60x net on CSBA Q2 2026.
    if _is_depository and "revenue" not in F:
        _nii = ttm_vals.get("bank_net_interest_income")
        _noninterest = ttm_vals.get("bank_noninterest_income") or 0
        _basis_note = None
        if _nii is not None:
            _rev_val = _nii + _noninterest
            _basis_note = (f"net interest income {_nii:,.0f} (InterestIncomeExpenseNet) + "
                           f"noninterest income {_noninterest:,.0f}")
            _src = F.get("bank_net_interest_income")
        else:
            _gross_ii = ttm_vals.get("bank_interest_income_gross")
            _gross_ie = ttm_vals.get("interest_expense")
            if _gross_ii is not None and _gross_ie is not None:
                _rev_val = (_gross_ii - _gross_ie) + _noninterest
                _basis_note = (f"gross interest income {_gross_ii:,.0f} - interest expense "
                               f"{_gross_ie:,.0f} + noninterest income {_noninterest:,.0f} "
                               f"(net interest income tag absent)")
                _src = F.get("bank_interest_income_gross")
            else:
                _src = None
        if _basis_note is not None:
            F["revenue"] = {"value": _rev_val, "unit": "USD", "period": _src.get("period"),
                            "period_end": _src.get("period_end"),
                            "period_start": _src.get("period_start"),
                            "tag": "BANK BASIS (fincard.py-072, not an XBRL revenue concept)",
                            "latest_quarter_end": _src.get("latest_quarter_end")}
            ttm_vals["revenue"] = _rev_val
            card["flags"] = [f for f in card["flags"] if f != "revenue: no XBRL tag found"]
            card["flags"].append(
                f"BANK BASIS: revenue = net interest income + noninterest income "
                f"({_basis_note}); not comparable to a non-financial issuer's top line "
                f"(fincard.py-072).")

    # quarantine stale flows: a concept whose data ends >270 days before the freshest
    # concept was likely reported under a retired tag — keep the figure (flagged) but
    # NEVER feed it into derived values (stale capex inside FCF is silent poison)
    ends = {n: (F[n].get("period_end") or F[n].get("latest_quarter_end"))
            for n in ttm_vals if n in F}
    newest_end = max((e for e in ends.values() if e), default="")
    for n, e in ends.items():
        if e and newest_end and _days(e, newest_end) > 270:
            F[n]["STALE"] = f"data ends {e}, {_days(e, newest_end)}d behind freshest concept — tag likely retired"
            if n in EPISODIC_FLOWS or n in DISPLAY_ONLY:
                # Not a defect: the company stopped doing the thing. Recorded, not flagged.
                F[n]["not_reported"] = (f"last reported {e}; nothing since. For {n} that normally "
                                        f"means the company did none — not that the tag moved.")
                F[n].pop("STALE", None)
            elif n in AUX_ONLY_FLOWS:
                pass  # excluded from ttm_vals below, but no standalone flag — see AUX_ONLY_FLOWS
            else:
                card["flags"].append(f"{n}: STALE ({F[n]['STALE']}) — excluded from derived values")
            del ttm_vals[n]

    def component_sum(name):
        """INSTANT_SUM fallback: rebuild an annual-only total from the current/
        noncurrent split the issuer does tag quarterly. All components or nothing."""
        allowed = INSTANT_SUM_TICKERS.get(name)
        if allowed is not None and tk.upper() not in allowed:
            return None, []
        comps = INSTANT_SUM.get(name) or []
        per = {}
        for ctag in comps:
            for r in gaap.get(ctag, {}).get("units", {}).get("USD", []):
                if r.get("end") is None or r.get("val") is None:
                    continue
                at = per.setdefault(r["end"], {})
                if ctag not in at or (r.get("filed") or "") > (at[ctag].get("filed") or ""):
                    at[ctag] = r
        pts = [{"end": e, "val": sum(x["val"] for x in at.values()),
                "form": next(iter(at.values())).get("form"),
                "filed": next(iter(at.values())).get("filed")}
               for e, at in sorted(per.items()) if len(at) == len(comps)]
        return ("+".join(comps), pts) if pts else (None, [])

    for name in INSTANT:
        tag, rows = rows_for(INSTANT, name)
        vals = sorted([r for r in rows if r.get("end") and r.get("val") is not None],
                      key=lambda r: (r["end"], r.get("filed") or ""))
        ctag, cpts = component_sum(name)
        if cpts and (not vals or cpts[-1]["end"] > vals[-1]["end"]):
            tag, vals = ctag, cpts
        if not vals:
            if name in ("cash", "equity", "total_assets"):
                card["flags"].append(f"{name}: no XBRL tag found")
            continue
        v = vals[-1]
        F[name] = {"value": v["val"], "unit": "USD", "asof": v["end"], "tag": tag,
                   "form": v.get("form"), "filed": v.get("filed"),
                   **({"note": "sum of the components above — issuer tags the total "
                               "only annually"} if tag == ctag else {})}
        seen = {}
        for r in vals:
            seen[r["end"]] = r["val"]
        S[name] = {"points": [{"asof": k, "value": seen[k]} for k in sorted(seen)[-12:]]}

    # SOURCED OVERRIDES, INSTANT twin of the FLOW block above (added 2026-08-25,
    # quality.py-043): some issuers carry TWO simultaneous, genuinely additive debt
    # instruments where our tag map can only pick ONE (rows_for keeps the freshest single
    # tag; it does not sum). INSG (Inseego) reports LongTermLineOfCredit 10,000,000 AND
    # SecuredLongTermDebt 50,291,000 at the same 2026-06-30 date — two distinct, non-
    # overlapping instruments (confirmed against the balance sheet: noncurrent liabilities
    # 66,618,000 = 50,291,000 + 10,000,000 + OperatingLeaseLiabilityNoncurrent 2,381,000 +
    # OtherLiabilitiesNoncurrent 3,754,000 = 66,426,000, within 192,000/0.3%). Adding
    # SecuredLongTermDebt as a plain alternate would make rows_for pick ONE of the two
    # (whichever is freshest/first-listed) and silently drop the other — same
    # understatement risk as the bug this file exists to avoid. MANUAL is the existing,
    # narrower escape hatch (PM-verified, quoted, flagged) for exactly this shape; applied
    # to INSTANT concepts here for the first time, same rules as the FLOW version.
    for name, ov in _manual_for(tk).items():
        if name not in INSTANT:
            continue
        existing = F.get(name)
        # Strict `>`, not `>=` (unlike the FLOW version above): the FLOW case exists for
        # STALENESS (an equally-fresh XBRL tag is trusted over a frozen manual figure
        # because both would compute the SAME thing). This INSTANT case exists for
        # ADDITIVITY — INSG's single-tag pick (LongTermLineOfCredit alone) is EQUALLY
        # fresh as the MANUAL sum and still wrong, because freshness never told rows_for
        # to add a second simultaneous instrument in the first place. A tie must go to
        # MANUAL here; only a STRICTLY newer filing (a real reason to re-key) defers to it.
        if existing and (existing.get("asof") or "") > (ov.get("period_end") or ""):
            continue
        F[name] = {"value": ov["value"], "unit": "USD", "asof": ov["period_end"],
                   "tag": "MANUAL (not read by the XBRL pass)", "source": "MANUAL — PM-verified",
                   "quote": ov["quote"], "doc": ov["doc"], "entered": ov["entered"],
                   "formula": ov.get("formula")}
        card["flags"].append(
            f"{name}: MANUAL figure — not read by the XBRL pass, keyed from the printed "
            f"statement ({ov['doc']}, entered {ov['entered']}). Quote on the figure. Derived "
            f"values built on it inherit this: verify the quote before quoting the derivation.")

    # A debt_lt/debt_current resolved ONLY via a finance-lease tag (fincard.py-022) is a
    # real reported figure, but not necessarily the issuer's WHOLE long-term debt: AES
    # resolves 714,000,000 this way while reporting no other debt-like concept anywhere in
    # companyfacts, for a $54B-asset utility holding company whose conventional bonds are
    # plausibly sitting in an extension namespace this scan cannot see (same shape as
    # ARI's `ari:` debt tag). Apply the SAME two-condition standard used for zero-proof
    # (fincard.py-024): flag unless the balance sheet foots AND no other debt-like concept
    # exists — TLS clears both (its total_liabilities reconciles with the two finance-
    # lease figures already on the card) and stays silent; AES clears neither (no
    # total_liabilities tag to foot against at all) and is flagged for review.
    #
    # FIXED 2026-08-25 (quality.py-043 blast-radius review): the condition below was
    # INVERTED — `if _debt_like_hits(...): continue` SKIPPED the flag exactly when a hit
    # existed, i.e. exactly when there WAS other debt out there our tag map cannot resolve.
    # That is the one case this check exists to catch. Live and silent on HUT: debt_lt read
    # FinanceLeaseLiability=0 at 2026-06-30 while the issuer's own DebtInstrumentCarryingAmount
    # showed 7,735,104,000 at the same date — a 7.7B debt understatement with ZERO flags on
    # the card, the exact "PROVEN ZERO on a real debt" shape fincard.py-022 was written to
    # stop, reintroduced by this one inverted condition. Also silent on PRI (NotesPayable
    # 595,716,000 unresolved against a FinanceLeaseLiability debt_lt of ~1,001,000). "Clears
    # both -> silent" from the doctrine above means BOTH conditions must hold to stay quiet;
    # either failing must flag, so a hit alone is now sufficient to flag, not to suppress.
    for _dn in ("debt_lt", "debt_current"):
        _fig = F.get(_dn)
        if not _fig or not (_fig.get("tag") or "").startswith("FinanceLeaseLiability"):
            continue
        _hits = _debt_like_hits(gaap, _fig["asof"])
        _foots = _foot_check(card, F, gaap, flag=False)[0]
        if not _hits and _foots is True:
            continue
        if _hits:
            hit_str = "; ".join(f"{c}={v:,.0f}" for c, v in _hits[:4])
            card["flags"].append(
                f"{_dn}: sourced ONLY from a finance-lease tag ({_fig['tag']} = "
                f"{_fig['value']:,.0f} at {_fig['asof']}) — but the issuer ALSO reports "
                f"{hit_str} at the same date, a debt-like concept our tag map does not "
                f"resolve into debt_lt/debt_current. Treat {_fig['value']:,.0f} as a LOWER "
                f"BOUND, not the whole debt line (fincard.py-022/quality.py-043).")
        else:
            card["flags"].append(
                f"{_dn}: sourced ONLY from a finance-lease tag ({_fig['tag']} = "
                f"{_fig['value']:,.0f} at {_fig['asof']}) — no other debt-like XBRL concept "
                f"found, and the balance sheet cannot be footed to confirm nothing else is "
                f"missing. If this issuer carries conventional debt under an extension "
                f"namespace (see ARI), it is not reflected here.")

    # same quarantine as FLOW above, applied to balance-sheet points in time: a debt/asset
    # tag that stops updating while cash/equity/total_assets keep filing quarterly is a
    # retired tag serving a stale carrying value, not "unchanged" (ARI debt_lt served a
    # 2021-09-30 LongTermDebt figure as current — caught by fincheck 2026-08-13)
    inst_ends = {n: F[n].get("asof") for n in INSTANT if n in F}
    # THE BALANCE-SHEET DATE, and it is not simply the newest instant on the card.
    # `shares_out` comes off the 10-K COVER PAGE and is dated the filing date (KLAC:
    # 2026-08-03) while the balance sheet it accompanies is 2026-06-30. Taking the max
    # across all instants therefore invents a date on which NO balance-sheet line exists,
    # which (a) inflated every staleness measurement by the cover-page lag and (b) made the
    # filing rescue match on a date nothing is filed under — it found 0 candidates on 58 of
    # the 60 concepts it tried, which is why the first run rescued almost nothing.
    #
    # The balance-sheet date is the newest instant among lines that ARE the balance sheet.
    _CORE_BS = ("cash", "total_assets", "equity", "total_liabilities", "current_assets")
    inst_newest = max((F[n]["asof"] for n in _CORE_BS if n in F and F[n].get("asof")),
                      default="") or max((e for e in inst_ends.values() if e), default="")
    stale_instant = set()
    for n, e in inst_ends.items():
        if e and inst_newest and _days(e, inst_newest) > 270:
            F[n]["STALE"] = f"data ends {e}, {_days(e, inst_newest)}d behind freshest concept — tag likely retired"
            if n in DISPLAY_ONLY:
                F[n]["not_used"] = ("stale, and no derived value reads it — recorded rather "
                                    "than flagged (see DISPLAY_ONLY in fincard.py)")
            elif n in ("lt_securities", "deposits"):
                # a retired asset tag can only leave net cash LOWER, the safe direction
                F[n]["not_used"] = "stale — left out of net_cash, recorded rather than flagged"
            else:
                card["flags"].append(f"{n}: STALE ({F[n]['STALE']}) — excluded from derived values")
            stale_instant.add(n)
    for n in _quarantine_other_bucket_debt(F, inst_newest):
        card["flags"].append(f"{n}: STALE ({F[n]['STALE']}) — excluded from derived values")
        stale_instant.add(n)

    # Before accepting "missing" or "stale" as the answer, read the filing. One HTTP fetch,
    # and only when something is actually unresolved.
    _wanted = [n for n in RESCUE
               if n in stale_instant or n not in F]
    if _wanted and inst_newest:
        try:
            _n = _rescue_instant(card, F, cik, _wanted, inst_newest)
            for n in list(stale_instant):
                if F.get(n, {}).get("source") == "filing-extension":
                    stale_instant.discard(n)   # rescued: it is a live figure again
        except Exception as e:
            card["flags"].append(f"filing-rescue failed ({type(e).__name__}: {str(e)[:60]})")
        # Whatever the filing could not supply, the balance sheet may still be able to
        # PROVE is zero. Run last, on what is still unresolved.
        try:
            _left = [n for n in _wanted if F.get(n, {}).get("source") != "filing-extension"]
            if not _rescue_ran(card):
                # PM 2026-09-25: EXHAUSTIVENESS scans companyfacts, which never carries an
                # issuer's EXTENSION concepts — only the filing rescue reads those. With the
                # rescue down, ARI's ari:DebtRelatedToRealEstateOwnedHeldForInvestment
                # (371,428K, 10-Q filed 2026-08-10) was printed "ZERO, CHECKED" and fired a
                # false reo_debt BREACH on a held name's tripwire (2026-09-17, 09-22, 09-25).
                if _left:
                    card["flags"].append(
                        f"zero-proof skipped — the filing rescue did not run, so extension-tagged "
                        f"concepts were never read; {', '.join(_left)} stay UNKNOWN, not zero")
                _left = []
            for n in _zero_proof(card, F, _left, gaap):
                stale_instant.discard(n)
        except Exception as e:
            card["flags"].append(f"zero-proof failed ({type(e).__name__}: {str(e)[:60]})")

    sh_rows = (dei.get("EntityCommonStockSharesOutstanding", {}).get("units", {}) or {}).get("shares", [])
    if sh_rows:
        sh_rows.sort(key=lambda r: (r.get("end") or "", r.get("filed") or ""))
        s = sh_rows[-1]
        F["shares_out"] = {"value": s["val"], "unit": "shares", "asof": s.get("end"),
                           "tag": "dei:EntityCommonStockSharesOutstanding", "form": s.get("form"),
                           "note": "dei may cover ONE class only on multi-class issuers — see cross_checks"}
        seen_sh = {}  # dedupe: several filings restate the same as-of date
        for r in sh_rows:
            if r.get("end"):
                seen_sh[r["end"]] = r["val"]
        S["shares_out"] = {"points": [{"asof": k, "value": seen_sh[k]} for k in sorted(seen_sh)[-16:]]}

    # multi-class rescue: trigger whenever companyfacts served nothing, or something
    # more than 270 days old — see _shares_out_rescue's docstring for why that happens.
    _cur_end = F.get("shares_out", {}).get("asof")
    if not _cur_end or _days(_cur_end, now[:10]) > 270:
        _resc = _shares_out_rescue(cik, tk)
        if _resc:
            _val, _asof, _n = _resc
            if not _cur_end or _asof > _cur_end:
                F["shares_out"] = {
                    "value": _val, "unit": "shares", "asof": _asof,
                    "tag": f"dei:EntityCommonStockSharesOutstanding ({_n} class(es), filing-summed)",
                    "source": "filing-extension",
                    "note": (f"companyfacts served no current non-dimensional shares fact "
                             f"(multi-class issuer, or filer switched to per-class tagging) — "
                             f"summed {_n} class(es) from the issuer's own latest 10-Q/10-K "
                             f"instead of using a stale companyfacts figure.")}
                card.setdefault("rescued", []).append(
                    {"concept": "shares_out", "value": _val, "asof": _asof, "classes": _n})

    # SOURCED OVERRIDE, shares_out (fincard.py-195/199): shares_out is not a FLOW/INSTANT
    # concept — it comes off the dei fact directly, above — so it needs its own override
    # point. Same additivity/staleness logic as the INSTANT block: a strictly newer manual
    # figure wins (a post-emergence share count beating a pre-emergence dei tag, e.g. QVCG's
    # dei value of 1 share stuck at its 2026-06-30 pre-reorg 10-Q); an equally-fresh XBRL
    # figure is trusted over MANUAL.
    _man_sh = _manual_for(tk).get("shares_out")
    if _man_sh:
        existing = F.get("shares_out")
        if not existing or (existing.get("asof") or "") < (_man_sh.get("period_end") or ""):
            F["shares_out"] = {"value": _man_sh["value"], "unit": "shares",
                               "asof": _man_sh["period_end"],
                               "tag": "MANUAL (not read by the XBRL pass)",
                               "source": "MANUAL — PM-verified",
                               "quote": _man_sh["quote"], "doc": _man_sh["doc"],
                               "entered": _man_sh["entered"], "formula": _man_sh.get("formula")}
            card["flags"].append(
                f"shares_out: MANUAL figure — not read by the XBRL pass, keyed from the "
                f"printed statement ({_man_sh['doc']}, entered {_man_sh['entered']}). Quote "
                f"on the figure. Market cap and EV inherit this: verify the quote before "
                f"quoting the derivation.")

    # PENNY / PRE-FUNDED WARRANTS (memo fincard-reverse-acquisition-and-penny-warrants,
    # 2026-12-16): shares in all but name, missing from the cover count. A MANUAL count is
    # already the PM's economic figure and is left alone.
    _sh = F.get("shares_out")
    if _sh and _sh.get("source") != "MANUAL — PM-verified" and inst_newest \
            and _penny_gate(gaap, basis, _sh["value"], inst_newest):
        try:
            _acc, _pform, _pdate, _pfs = _latest_filing_facts(cik)
            _econ, _pdet = _penny_warrant_shares(_pfs, _sh["value"], inst_newest)
        except Exception as e:
            _econ, _pdet = None, None
            card["flags"].append(f"penny-warrant check failed ({type(e).__name__}: "
                                 f"{str(e)[:60]}) — shares_out is the cover count only")
        if _econ:
            _pdet.update({"form": _pform, "filed": _pdate, "accession": _acc})
            F["shares_out"] = {**_sh, "value": _econ, "dei_value": _sh["value"],
                               "tag": f"{_sh['tag']} + penny warrants",
                               "penny_warrants": _pdet,
                               "note": (f"economic count: the cover count {_sh['value']:,.0f} "
                                        f"plus {_pdet['warrant_shares']:,.0f} shares behind "
                                        f"warrants at a nominal strike, read from the "
                                        f"{_pform} filed {_pdate}")}
            _how = (f"the filer's own total {_pdet['tag']} at {_pdet['asof']}"
                    if _pdet["method"] == "filer total" else
                    f"{len(_pdet['classes'])} warrant class(es) with a strike under "
                    f"${PENNY_STRIKE} or named pre-funded")
            card["flags"].append(
                f"SHARES INCLUDE PENNY WARRANTS: cover count {_sh['value']:,.0f} + "
                f"{_pdet['warrant_shares']:,.0f} warrant shares = {_econ:,.0f} ({_how}, "
                f"{_pform} filed {_pdate}). Market cap and per-share figures use {_econ:,.0f}; "
                f"Finnhub's market cap counts the cover shares only.")
        elif _pdet:
            card["flags"].append(f"penny warrants: {_pdet} — shares_out is the cover count "
                                 f"only; check the equity note")

    # preferred liquidation preference — COMMON book value must exclude it (BOOK.md
    # fincard defect (b), 2026-08-13: ARI printed BVPS 9.79 against 8.47 true, because
    # $169.26M of preferred sits inside StockholdersEquity). Kept outside INSTANT so a
    # redeemed preferred can't raise a STALE flag; only applied when it is at least as
    # current as the equity figure it is subtracted from.
    pref_rows = [r for r in (gaap.get("PreferredStockLiquidationPreferenceValue", {})
                             .get("units", {}) or {}).get("USD", [])
                 if r.get("end") and r.get("val") is not None]
    if pref_rows:
        p = max(pref_rows, key=lambda r: (r["end"], r.get("filed") or ""))
        F["preferred_liq_pref"] = {"value": p["val"], "unit": "USD", "asof": p["end"],
                                   "tag": "PreferredStockLiquidationPreferenceValue",
                                   "form": p.get("form"), "filed": p.get("filed"),
                                   "note": "aggregate; subtracted from equity for COMMON book value"}

    # ---------------- derived, formulas attached ----------------
    D = card["derived"]

    def gv(name):
        if name in stale_instant:
            return None
        return (F.get(name) or {}).get("value")

    def put(key, value, formula, note=""):
        if value is not None:
            D[key] = {"value": round(value, 4) if isinstance(value, float) else value,
                      "formula": formula, **({"note": note} if note else {})}

    cash, sti = gv("cash") or 0, gv("st_investments") or 0
    # SAME BALANCE SHEET (numbers 2026-09-26): net_cash adds st_investments to cash, so both
    # must come off one balance sheet. The staleness guard only quarantines a tag >1y behind;
    # inside that year a sti fact from another date was summed silently. FOXXW: Marketable-
    # Securities 35,000,000 dated 2025-11-05 (an event date, not a quarter end) added to the
    # 2026-03-31 cash of 3,190,474 — net cash 38.1M on 28.1M of TOTAL ASSETS. Excluded and
    # said so, never summed: the direction of this error always flatters.
    # Before excluding, read the statement's own subtotal at the cash date: JAZZ tags
    # CashCashEquivalentsAndShortTermInvestments 2,199,800,000 at 2026-06-30 against cash
    # 1,619,800,000, i.e. 580,000,000 of short-term investments — while the mapped tag's
    # newest fact was 2,441,899,000 at 2025-12-31, which overstated net cash by 1.86B.
    _sti_f, _cash_f = F.get("st_investments") or {}, F.get("cash") or {}
    if sti and _sti_f.get("asof") and _cash_f.get("asof") and _sti_f["asof"] != _cash_f["asof"]:
        _combo = [r for r in (gaap.get("CashCashEquivalentsAndShortTermInvestments", {})
                              .get("units", {}) or {}).get("USD", [])
                  if r.get("end") == _cash_f["asof"] and r.get("val") is not None]
        _combo_v = max(_combo, key=lambda r: r.get("filed") or "")["val"] if _combo else None
        if _combo_v is not None and _combo_v >= cash:
            card["flags"].append(
                f"ST_INVESTMENTS OFF-DATE: {sti:,.0f} is dated {_sti_f['asof']}, not the "
                f"{_cash_f['asof']} balance sheet cash comes from — net_cash uses "
                f"{_combo_v - cash:,.0f} instead (CashCashEquivalentsAndShortTermInvestments "
                f"{_combo_v:,.0f} - cash {cash:,.0f}, same date).")
            sti = _combo_v - cash
        else:
            card["flags"].append(
                f"ST_INVESTMENTS OFF-DATE: {sti:,.0f} is dated {_sti_f['asof']}, not the "
                f"{_cash_f['asof']} balance sheet cash comes from — EXCLUDED from net_cash "
                f"(mixed-date sum). If the issuer still holds it under a line the card does "
                f"not map, net_cash and EV are understated by up to that much; check the "
                f"latest balance sheet.")
            sti = 0
    dlt, dcur = gv("debt_lt") or 0, gv("debt_current") or 0
    # a QUARANTINED debt figure must poison net cash LOUDLY — DXC lesson 2026-08-13:
    # $2.37B of LTD sat stale-excluded while net_cash printed as cash alone, and a
    # screen ranked DXC top on the phantom "net cash"
    stale_debt = ""
    for dk in ("debt_lt", "debt_current"):
        fdk = F.get(dk) or {}
        if fdk.get("STALE") and fdk.get("value"):
            stale_debt += (f" {dk} tag STALE (last known {fdk['value']:,.0f} at "
                           f"{fdk.get('asof')}) excluded —")
    if gv("cash") is not None:
        put("total_debt", dlt + dcur, f"debt_lt {dlt:,.0f} + debt_current {dcur:,.0f}",
            "excl. operating leases (see operating_lease_liab figure); missing tags count as 0"
            + stale_debt)
        if _is_depository:
            # BANK EV SUPPRESSION (fincard.py-072, PM decision 2026-08-28): for a
            # depository, deposits and borrowings are OPERATING liabilities, so "net
            # cash" and enterprise value are not imprecise here, they are undefined —
            # skip them the way the card already skips market_cap for a non-primary
            # security, reason printed. net_cash staying unset here cascades: EV,
            # ev_over_revenue, ev_over_ebitda and ev_over_fcf are all built ONLY when
            # net_cash is present, below. Keep market_cap, pe and price_over_book —
            # those are the right rulers for a bank.
            card["flags"].append(
                "BANK: net_cash/enterprise_value/ev_over_revenue/ev_over_ebitda not "
                "computed — for a depository, deposits and borrowings are operating "
                "liabilities, not financing debt, so net cash and EV are undefined "
                "(fincard.py-072, PM 2026-08-28). Use market_cap, pe and "
                "price_over_book instead.")
        elif _is_reorg:
            # REORG SUPPRESSION (numbers, 2026-09-19, ask fincard.py-235) — same shape as
            # BANK EV SUPPRESSION above: LiabilitiesSubjectToCompromise carries no
            # debt_lt/debt_current tag of its own, so net_cash/EV would print as if that
            # entire unresolved pre-petition claim did not exist. Skip net_cash/EV/EV-
            # multiples/the DCF grid rather than guess how much of it becomes cash-pay
            # debt vs equity vs discharge — that split is fixed by the plan of
            # reorganization, not by this file. Keep market_cap, pe and price_over_book.
            card["flags"].append(
                f"IN REORG: net_cash/enterprise_value/ev_over_revenue/ev_over_ebitda/"
                f"ev_over_fcf/DCF grid not computed — LiabilitiesSubjectToCompromise "
                f"{_reorg_latest['val']:,.0f} at {_reorg_latest['end']} is excluded from "
                f"debt_lt/debt_current (neither tag covers it), so those figures would be "
                f"UNQUOTABLE-REORG, not merely imprecise. How much of this liability "
                f"becomes cash-pay debt vs equity vs discharge is fixed by the plan of "
                f"reorganization — wait for a post-emergence balance sheet (fincard.py-235). "
                f"Use market_cap, pe and price_over_book instead.")
        else:
            _xtra, _xparts, _xflags = _net_cash_extras(F, gaap, stale_instant)
            card["flags"].extend(_xflags)
            put("net_cash", cash + sti + _xtra - dlt - dcur,
                f"cash {cash:,.0f} + st_investments {sti:,.0f}"
                + "".join(f" + {p}" for p in _xparts)
                + f" - total_debt {dlt + dcur:,.0f}",
                f"as of {F['cash'].get('asof')}"
                + (stale_debt + " NET CASH UNRELIABLE until the current debt tag is found"
                   if stale_debt else ""))
            if stale_debt:
                card["flags"].append("NET CASH UNRELIABLE:" + stale_debt.rstrip("—") +
                                     " find the issuer's current debt tag (EV/multiples inherit this)")
    if gv("current_assets") is not None and gv("current_liabilities") is not None:
        put("working_capital", gv("current_assets") - gv("current_liabilities"),
            f"current_assets {gv('current_assets'):,.0f} - current_liabilities {gv('current_liabilities'):,.0f}")
        if gv("current_liabilities"):
            put("current_ratio", gv("current_assets") / gv("current_liabilities"),
                f"current_assets / current_liabilities")

    rev, ni, opi = ttm_vals.get("revenue"), ttm_vals.get("net_income"), ttm_vals.get("op_income")

    # INCOME IDENTITY (fincard.py-080): eps_diluted x shares_diluted_wavg ~= net_income
    # is an accounting identity, and nothing on the card checked it — 47 of 603 cards
    # failed by more than 3x. Runs on every card that states all three; the failure
    # families found so far: a proxy overwriting the 10-K's net_income (fincard.py-079,
    # fixed at the root in _pick_flow above), shares_diluted_wavg reported IN THOUSANDS
    # by the filer (ratio ~1/1000; SPH/NTNX/SUJA/TEM/NUVB — a genuine filer tagging
    # error this code cannot safely auto-correct without guessing a scale), and a
    # nonsense/corrupted share count from a bad restatement (fincard.py-080's TBLA case,
    # fixed at the root in _ttm's avg-branch scale guard above).
    #
    # PERIOD GATE (fincard.py-092, PM 2026-09-01, closed as a corpus diagnosis: 323/348
    # income-identity failures were this ONE shape, not 323 separate defects): the
    # original fix for a partial-period eps_diluted (ARI: 6mo eps 0.27, no TTM/FY yet)
    # was to flat-annualize it by day-count before comparing to net_income. That is
    # sound ONLY when net_income covers the annualized-to window. In practice
    # eps_diluted's only period on file is fiscal YTD (e.g. 2026-01-01..06-30) while
    # net_income has already assembled a true TTM via ytd-diff quarters (e.g.
    # 2025-07-01..2026-06-30) — a DIFFERENT 12 months, half of which (H2'25) the flat
    # H1'26-run-rate never saw. Annualizing does not reconstruct that TTM; it compares
    # two numbers for different windows and calls the gap a defect (ANGX, ARVN, CENX,
    # ... 20 of tonight's 22 opens). Gate: only run the identity check when eps_diluted
    # and net_income cover the SAME window (_same_period) and compare them RAW, no
    # annualization — which also fixes the inverse bug the annualize-always approach
    # introduced (KEEL: eps_diluted and net_income already share the same 180d YTD
    # window, so annualizing eps and comparing to the un-annualized net_income falsely
    # doubled the implied figure; ratio 2.03x with the raw comparison at 1.0026x).
    # SILENT CARDS (fincard.py-152, coo 2026-09-06 / numbers 2026-09-08): the check
    # below used to run only `if ni and eps_d is not None and shd:` — when net_income
    # was stated but eps_diluted or shares_diluted_wavg had been STALE-excluded from
    # ttm_vals (deleted a few dozen lines above, in the same pass that used to mark
    # them `not_reported` under DISPLAY_ONLY — fixed separately, see DISPLAY_ONLY
    # above), that condition was False and NOTHING was written: no cross_check entry
    # at all, not even a "skipped" one. IQST/LBRDP/SEATW/SLNG/WMG/XRXDW all stated
    # net_income, eps_diluted AND shares_diluted_wavg as FIGURES on the card while
    # cross_checks['income_identity'] was silently absent — indistinguishable from a
    # card that never had the inputs to check in the first place. Every other missing-
    # input shape here (period mismatch, fincard.py-092) already writes a "skipped"
    # entry; this makes absence-of-input do the same, so an empty cross_checks always
    # means "nothing to check", never "something was skipped without a trace".
    eps_d, shd = ttm_vals.get("eps_diluted"), ttm_vals.get("shares_diluted_wavg")
    if ni is not None and "net_income" in F and (eps_d is None or shd is None):
        _missing = [n for n, v in (("eps_diluted", eps_d), ("shares_diluted_wavg", shd)) if v is None]
        card["cross_checks"]["income_identity"] = {
            "net_income": ni, "eps_diluted": eps_d, "shares_diluted_wavg": shd, "ok": None,
            "skipped": f"{' and '.join(_missing)} unavailable — STALE-excluded (see the "
                f"figure's own STALE note) or never filed under a tag this card resolves. "
                f"Identity not checked (fincard.py-152)."}
    elif ni and eps_d is not None and shd:
        if not _same_period(F.get("eps_diluted"), F.get("net_income")):
            card["cross_checks"]["income_identity"] = {
                "net_income": ni, "eps_diluted": eps_d, "shares_diluted_wavg": shd,
                "ok": None,
                "skipped": "period mismatch: eps_diluted covers "
                    f"{(F.get('eps_diluted') or {}).get('period')!r}, net_income covers "
                    f"{(F.get('net_income') or {}).get('period')!r} — not the same "
                    "window, so the identity does not apply (fincard.py-092)."}
        else:
            implied_ni = eps_d * shd
            ratio = implied_ni / ni
            ok = 0.8 <= ratio <= 1.2
            card["cross_checks"]["income_identity"] = {
                "net_income": ni, "eps_diluted": eps_d, "shares_diluted_wavg": shd,
                "implied_net_income": round(implied_ni), "ratio": round(ratio, 4), "ok": ok}
            if not ok:
                if 0.0001 <= abs(ratio) <= 0.005:
                    cause = ("shares_diluted_wavg looks reported IN THOUSANDS by the filer "
                             "(ratio ~1/1000 of expected) — do not trust the raw share count")
                elif abs(ratio) >= 5 or 0 < abs(ratio) <= 0.2:
                    cause = ("shares_diluted_wavg or net_income looks implausible — check for "
                             "a filer scale error or bad restatement")
                else:
                    cause = ("could be a proxy-form overwrite, wrong tag pick, or unit "
                             "mismatch — but also check for a legitimate accounting reason "
                             "before assuming a defect: preferred dividends removed from "
                             "the EPS numerator but not from net_income, discontinued-ops/"
                             "NCI allocation, or 2-decimal EPS rounding on a huge share count")
                card["flags"].append(
                    f"INCOME IDENTITY FAILS: eps_diluted {eps_d} x shares_diluted_wavg "
                    f"{shd:,.0f} = {implied_ni:,.0f}, a {ratio:.4g}x ratio to stated "
                    f"net_income {ni:,.0f} — {cause} (fincard.py-080/092). eps_diluted/"
                    f"shares_diluted_wavg feed no OTHER derived value but should not be "
                    f"quoted at face value until resolved.")

    # TAX-DRIVEN EARNINGS (fincard.py-085): a card can be internally CONSISTENT (eps x
    # shares ties to net_income) and still be externally MEANINGLESS — LYFT's FY2025
    # $2.9B deferred-tax valuation-allowance release put net_income POSITIVE
    # 2,865,671,000 against pretax_income NEGATIVE 5,388,000, printing pe 2.34 and
    # roe_pct 94.78 on a business that lost money pretax. Neither the income-identity
    # check above nor the balance-sheet identity catches this — only pretax vs net
    # disagreeing in sign or magnitude does. Flag, never hide: the earnings-derived
    # family (pe, net_margin_pct, roe_pct, eps_diluted) is unreliable; fcf-derived
    # values (fcf, ev_over_fcf, fcf_yield_pct) are cash, not earnings, and unaffected.
    # PERIOD GATE (fincard.py-092): same defect as the income-identity check above —
    # pretax_income's only period on file can be a fiscal-YTD window that does not
    # match net_income's assembled TTM (ARVN: pretax YTD 2026-01-01..06-30 vs net_income
    # TTM 2025-07-01..2026-06-30 — a 1105% "gap" between two different 12/6-month
    # windows, not a real tax item). Only compare when both cover the same window.
    pretax = ttm_vals.get("pretax_income")

    # NCI FIX (fincard.py-158, hunt 2026-09-06 / numbers 2026-09-08): the check below
    # used to compare pretax_income (BEFORE noncontrolling interests are split out —
    # its own tag name says so: IncomeLossFromContinuingOperations...Noncontrolling-
    # Interest) against net_income/NetIncomeLoss (AFTER the NCI split, parent-only),
    # and blamed any sign flip or big gap on tax. AMRC (Q2 2026 10-Q, six months ended
    # 2026-06-30): pretax_income 2,477,000, tax BENEFIT 3,047,000 -> consolidated net
    # income (ProfitLoss, still pre-NCI-split) 5,524,000, NCI takes 14,089,000 ->
    # net_income (parent-only) -8,565,000. Comparing pretax_income straight to
    # net_income called this a "sign flip" caused by tax; backwards — the tax benefit
    # HELPED (2,477 -> 5,524), NCI is what flipped the sign. Fetched here independently
    # (same _pick_flow/_ttm assembly the FLOW loop above uses) because rows_for
    # collapses FLOW["net_income"]'s two tags to one and NetIncomeLoss wins the
    # freshness tie, discarding ProfitLoss even when both are filed.
    _pl_rows = gaap.get("ProfitLoss", {}).get("units", {}).get("USD", [])
    _pl_q, _pl_a, _pl_ytd = _pick_flow(_pl_rows, derive=True)
    _pl_val, _pl_period, _pl_end, _pl_start = _ttm(_pl_q, _pl_a, _pl_ytd, mode="sum")
    _pl_fig = {"period_start": _pl_start, "period_end": _pl_end} if _pl_val is not None else None

    if pretax is not None and _pl_val is not None and _same_period(_pl_fig, F.get("pretax_income")):
        # TAX isolated at the CONSOLIDATED level — both legs are pre-NCI-split, so the
        # only thing that can move between them is the tax line.
        _tax_sign_flip = pretax != 0 and _pl_val != 0 and (_pl_val > 0) != (pretax > 0)
        _tax_gap_pct = abs(_pl_val - pretax) / abs(_pl_val) * 100 if _pl_val else 0
        if _tax_sign_flip or _tax_gap_pct > 50:
            card["flags"].append(
                f"TAX-DRIVEN EARNINGS: ProfitLoss (consolidated, pre-NCI-split) "
                f"{_pl_val:,.0f} vs pretax_income {pretax:,.0f} "
                f"({'sign flip' if _tax_sign_flip else f'{_tax_gap_pct:.0f}% gap'}) — a "
                f"one-time tax item (e.g. a deferred-tax valuation-allowance release/"
                f"charge), not operating performance, is driving consolidated earnings. "
                f"pe, net_margin_pct, roe_pct and eps_diluted are TAX-DRIVEN, not "
                f"earnings-driven — do not rank or screen on them without naming the "
                f"tax item. fcf, ev_over_fcf and fcf_yield_pct are cash-derived and "
                f"unaffected (fincard.py-085/158).")
    elif ni is not None and pretax is not None and ni != 0 \
            and _same_period(F.get("net_income"), F.get("pretax_income")):
        # FALLBACK — ProfitLoss absent or off-period (the common case: most issuers
        # carry no noncontrolling interest and never file ProfitLoss separately from
        # NetIncomeLoss). Original check, unchanged, so an issuer with no NCI story
        # sees no regression from this fix.
        sign_flip = pretax != 0 and (ni > 0) != (pretax > 0)
        gap_pct = abs(ni - pretax) / abs(ni) * 100
        if sign_flip or gap_pct > 50:
            card["flags"].append(
                f"TAX-DRIVEN EARNINGS: net_income {ni:,.0f} vs pretax_income {pretax:,.0f} "
                f"({'sign flip' if sign_flip else f'{gap_pct:.0f}% gap'}) — a one-time tax "
                f"item (e.g. a deferred-tax valuation-allowance release/charge), not "
                f"operating performance, is driving net income. pe, net_margin_pct, "
                f"roe_pct and eps_diluted are TAX-DRIVEN, not earnings-driven — do not rank "
                f"or screen on them without naming the tax item. fcf, ev_over_fcf and "
                f"fcf_yield_pct are cash-derived and unaffected (fincard.py-085).")

    # NCI-DRIVEN EARNINGS (fincard.py-158): the SEPARATE wedge the fix above isolates —
    # ProfitLoss (consolidated, pre-NCI-split) vs net_income/NetIncomeLoss (parent-only,
    # post-NCI-split). AMRC: 5,524,000 vs -8,565,000, a sign flip entirely explained by
    # the 14,089,000 NCI take, none of it tax. pe/net_margin_pct/roe_pct/eps_diluted are
    # all computed off net_income and inherit this; fcf-derived values are unaffected.
    if _pl_val is not None and ni is not None and ni != 0 \
            and _same_period(_pl_fig, F.get("net_income")):
        _nci_sign_flip = ni != 0 and _pl_val != 0 and (_pl_val > 0) != (ni > 0)
        _nci_gap_pct = abs(_pl_val - ni) / abs(_pl_val) * 100 if _pl_val else 0
        if _nci_sign_flip or _nci_gap_pct > 50:
            card["flags"].append(
                f"NCI-DRIVEN EARNINGS: net_income (parent-only) {ni:,.0f} vs ProfitLoss "
                f"(consolidated, incl. NCI) {_pl_val:,.0f} "
                f"({'sign flip' if _nci_sign_flip else f'{_nci_gap_pct:.0f}% gap'}) — "
                f"noncontrolling interests, not tax or operating performance, are "
                f"driving the parent-only net_income figure. pe, net_margin_pct, "
                f"roe_pct and eps_diluted are computed off net_income and inherit this; "
                f"fcf, ev_over_fcf and fcf_yield_pct are cash-derived and unaffected "
                f"(fincard.py-158).")

    if opi is None and rev is not None and ttm_vals.get("costs_and_expenses") is not None:
        opi = rev - ttm_vals["costs_and_expenses"]
        put("op_income_calc", opi,
            f"revenue {rev:,.0f} - costs_and_expenses {ttm_vals['costs_and_expenses']:,.0f}",
            "issuer's income statement has no OperatingIncomeLoss subtotal — this is "
            "revenue minus the statement's own 'Total costs and expenses' line, the "
            "subtotal that precedes Other Income/Expense on the face of the statement")
        if F.get("op_income"):
            F["op_income"]["note"] = (
                f"STALE tag, retained for reference only — use derived.op_income_calc "
                f"({opi:,.0f}) for the current computed figure (fincard.py-089).")
    cfo, capex, capex_sw = ttm_vals.get("cfo"), ttm_vals.get("capex"), ttm_vals.get("capex_software")
    capex_note = ""
    # capex_sw must cover a comparable SPAN to capex before being summed — "single period
    # on file" is fincard's own label for LESS than a verified TTM/FY (as little as one
    # half-year), and summing that partial window against the other concept's full TTM/FY
    # silently mixes a 6-month figure into a 12-month total. LTCH (blast-radius review,
    # 2026-08-22): capex YTD 2026-01-01..2026-06-30 (6mo, no TTM built yet) + capex_
    # software TTM 2025-07-01..2026-06-30 (12mo) — same period_end, HALF the actual span,
    # and the mismatch alone produced a 67,233% "addition" that had nothing to do with the
    # double-count risk fincard.py-033 was written to catch. TTM-vs-FY-fallback pairs (both
    # genuine ~12mo windows, just anchored on different fiscal-year-ends) are left alone —
    # that offset is the same order as tolerances already accepted elsewhere in this file.
    capex_sw_comparable = (
        "single period on file" not in (F.get("capex", {}).get("period") or "")
        and "single period on file" not in (F.get("capex_software", {}).get("period") or ""))
    if tk in CAPEX_SOFTWARE_NONCASH_OR_INCLUDED and capex_sw:
        # verified the OTHER way (see the dict above): DocuSign's own cash-flow statement
        # has no separate capitalized-software investing line, and DocuSign's own FCF
        # reconciliation ties to PP&E-only capex exactly — adding capex_software here
        # would double-count against a number that is already inside "capex" (fincard.py-084
        # new-card review, 2026-09-01). capex_software still stands as its own figure.
        capex_note = (f" capex_software {capex_sw:,.0f} is VERIFIED already included in "
                      f"PP&E-only capex {capex:,.0f} (not summed) — see "
                      f"CAPEX_SOFTWARE_NONCASH_OR_INCLUDED in fincard.py.")
    elif capex is not None and capex_sw and capex_sw_comparable:
        # ADDITIVE, not first-match (fincard.py-033, PM 2026-08-21): capex_software is a
        # separately-reported line, not an alternate tag for "capex" — see the FLOW comment
        # above. Anti-double-count: the two concepts are, by GAAP definition, mutually
        # exclusive cash-flow captions (PP&E purchases vs. capitalized software development,
        # which lands on the balance sheet as an intangible, never PP&E), so summing them
        # sums two different reported dollars rather than counting one dollar twice. TLS
        # proof (2026-08-21 repro): CFO 8,833 - PP&E capex 246 - software capex 1,970 (H1) =
        # 6,617, matching the issuer's OWN "Free Cash Flow" press-release figure to the
        # dollar; the PP&E-only card read 17.99% FCF margin against TLS's reported 13.9%.
        # Still flagged past a materiality threshold rather than trusted blindly — if some
        # future issuer's PP&E tag turns out to already subsume software spend, a >20% jump
        # is the signal that surfaces it for review instead of silently doubling the figure.
        combined = capex + capex_sw
        pct_added = (capex_sw / capex) if capex else float("inf")
        capex_note = (f" capex is PP&E {capex:,.0f} + capitalized software {capex_sw:,.0f} "
                      f"(fincard.py-033) = {combined:,.0f}.")
        if pct_added > 0.20 and tk not in CAPEX_SOFTWARE_DISJOINT_VERIFIED:
            card["flags"].append(
                f"capex_software adds {pct_added * 100:,.0f}% on top of PP&E-only capex "
                f"({capex_sw:,.0f} added to {capex:,.0f}) — material; verify neither line "
                f"double-counts the other on this issuer's cash-flow statement (fincard.py-033).")
        capex = combined
    elif capex is not None and capex_sw and not capex_sw_comparable:
        card["flags"].append(
            f"capex_software resolved ({capex_sw:,.0f}, {F.get('capex_software', {}).get('period')}) "
            f"but is not yet a full TTM/FY — NOT combined into capex/FCF to avoid summing a "
            f"partial period against a full one; revisit once a full period is on file "
            f"(fincard.py-033).")
    elif cfo is not None and capex is None:
        # PROXY CHAIN (2026-08-13, LYFT forensic): some issuers tag NO cash-capex
        # line at all (LYFT's "purchases of property, equipment and scooter fleet"
        # is untagged in XBRL). Fall back to capitalized-software additions as an
        # explicit, labeled proxy before surrendering to the upper-bound flag.
        if capex_sw:   # a 0-proxy is no proxy — keep the honest upper-bound flag instead
            capex = capex_sw
            capex_note = (f" capex is a PROXY: capitalized software additions "
                          f"({F.get('capex_software', {}).get('period')}) — issuer tags no "
                          f"cash-capex line; true capex may differ, verify the cash-flow "
                          f"statement.")
    if cfo is not None:
        if capex is None:
            capex_note = (" CAPEX INVISIBLE TO XBRL API — this FCF is an UPPER BOUND (=CFO). "
                          "Known cause: the companyfacts API OMITS issuer-extension tags entirely "
                          "(LYFT tags its capex line 'lyft:', 2026-08-13 forensic) — the number "
                          "exists only in the printed statement; QUOTE it from there.")
        put("fcf", cfo - (capex or 0), f"CFO {cfo:,.0f} - capex {capex or 0:,.0f}",
            "FCF is NOT operating cash flow — capex subtracted (2026-08-12 LYFT lesson). "
            + (F.get("cfo", {}).get("period") or "") + capex_note)
        if "PROXY" in capex_note:
            card["flags"].append("capex is a software-additions PROXY (no cash-capex tag) — "
                                 "fcf approximate; " + capex_note.strip())
    if opi is not None and ttm_vals.get("dna") is not None:
        put("ebitda_approx", opi + ttm_vals["dna"],
            f"op_income {opi:,.0f} + D&A {ttm_vals['dna']:,.0f}", "approximation")
    gp = ttm_vals.get("gross_profit")
    if gp is None and rev is not None and ttm_vals.get("cogs") is not None:
        gp = rev - ttm_vals["cogs"]
        put("gross_profit_calc", gp, f"revenue {rev:,.0f} - cogs {ttm_vals['cogs']:,.0f}")
        # a STALE gross_profit tag (issuer stopped filing GrossProfit — no alternate tag
        # exists to rescue it, e.g. HALO's last GrossProfit fact is 2020-12-31) is still
        # excluded from ttm_vals above but its OLD value stays sitting in figures.gross_
        # profit, unqualified — a reader pulling figures directly (not derived) sees a
        # $12.6M "gross profit" against a $1.37B rev-cogs reality with nothing on the raw
        # figure itself pointing at the fix (fincard.py-089). Point it at the fresh number.
        if F.get("gross_profit"):
            F["gross_profit"]["note"] = (
                f"STALE tag, retained for reference only — use derived.gross_profit_calc "
                f"({gp:,.0f}) for the current computed figure (fincard.py-089).")
    if rev:
        for label, num in (("gross_margin_pct", gp), ("op_margin_pct", opi),
                           ("net_margin_pct", ni), ("fcf_margin_pct", (D.get("fcf") or {}).get("value")),
                           ("sbc_pct_revenue", ttm_vals.get("sbc"))):
            if num is not None:
                put(label, num / rev * 100, f"{num:,.0f} / revenue {rev:,.0f}")
    fr = F.get("revenue")
    if fr and fr.get("prior_period_value") is not None:
        # fincard.py-130: a raw value/prior-1 with no period check let VSNT print a
        # 181-day numerator over a 365-day prior as -52.8% "growth" and CALM compare
        # against a prior period ending 2282 days early — gate on alignment, annualize
        # a partial current window the way ev_over_revenue already does, and flag
        # rather than silently drop so the dashboard/scout consumers see why.
        pv = fr["prior_period_value"]
        cur_start, cur_end = fr.get("period_start"), fr.get("period_end")
        prior_end = fr.get("prior_period_end")
        cur_days = _days(cur_start, cur_end) if cur_start and cur_end else None
        gap_days = _days(prior_end, cur_end) if prior_end and cur_end else None
        if pv <= 0:
            card["flags"].append(
                f"revenue_growth_pct SKIPPED — prior period revenue {pv:,.0f} "
                f"({fr.get('prior_period')}) is <= 0; percent growth is not meaningful "
                f"(fincard.py-130).")
        elif gap_days is None or not (270 <= gap_days <= 460):
            card["flags"].append(
                f"revenue_growth_pct SKIPPED — prior period ({fr.get('prior_period')}) does "
                f"not end 270-460d before the current period end ({cur_end}); not a comparable "
                f"window (fincard.py-130).")
        else:
            cur_val, note = fr["value"], ""
            if not cur_days or not (350 <= cur_days <= 380):
                if cur_days:
                    cur_val = fr["value"] * 365.0 / cur_days
                    note = (f"revenue annualized from a {cur_days}d partial-period flow "
                            f"({fr['value']:,.0f} -> {cur_val:,.0f}/yr) before comparing to the "
                            f"prior full period — no TTM/FY on file yet (fincard.py-130).")
                else:
                    note = ("current period length unknown — comparison may span an "
                            "unannualized partial period (fincard.py-130).")
            put("revenue_growth_pct", (cur_val / pv - 1) * 100,
                f"{cur_val:,.0f} vs {pv:,.0f} ({fr.get('prior_period')})", note)
            if note:
                card["flags"].append("revenue_growth_pct " + note)
    if ni is not None and gv("equity"):
        put("roe_pct", ni / gv("equity") * 100, f"net_income {ni:,.0f} / equity {gv('equity'):,.0f}",
            "period-end equity, not average")
    if opi is not None and gv("equity") is not None:
        ic = gv("equity") + (D.get("total_debt", {}).get("value") or 0) - cash - sti
        if ic > 0:
            put("roic_approx_pct", opi * 0.79 / ic * 100,
                f"op_income {opi:,.0f} x (1-21% tax) / (equity+debt-cash {ic:,.0f})", "rough approximation")
    ie = ttm_vals.get("interest_expense")
    if opi is not None and ie:
        # a single YTD interest figure is part of a year: TDG's 1,472M is nine months, and a TTM
        # op_income over it printed 3.1x coverage for a name at ~2.4x (2026-09-22). Annualised by
        # its own day-count and said so, the rule ev_over_fcf and pe already follow (fincard.py-045/068).
        _ie_days = _partial_period_days(F.get("interest_expense"))
        if _ie_days:
            _ann_ie = ie * 365.0 / _ie_days
            put("interest_coverage", opi / _ann_ie,
                f"op_income {opi:,.0f} / interest_expense(annualized) {_ann_ie:,.0f} "
                f"(interest_expense {ie:,.0f} over {_ie_days}d x 365/{_ie_days})",
                "interest is a partial-period (YTD) figure, annualized by day-count before "
                "dividing a full year of op_income by it")
        else:
            put("interest_coverage", opi / ie, f"op_income {opi:,.0f} / interest_expense {ie:,.0f}")
    eb = (D.get("ebitda_approx") or {}).get("value")
    td = (D.get("total_debt") or {}).get("value")
    # debt_over_ebitda suppressed for depositories too (fincard.py-072) — total_debt
    # is deposits/borrowings, a depository's operating liability, not leverage. Suppressed
    # in reorg (fincard.py-235) for the same reason net_cash/EV are: total_debt excludes
    # LiabilitiesSubjectToCompromise entirely, so it understates leverage, not merely
    # imprecisely.
    if eb and eb > 0 and td is not None and not _is_depository and not _is_reorg:
        _eb_days = _partial_period_days(F.get("dna"))
        if _eb_days:
            _ann_eb = eb * 365.0 / _eb_days
            put("debt_over_ebitda", td / _ann_eb,
                f"total_debt {td:,.0f} / approx EBITDA(annualized) {_ann_eb:,.0f} "
                f"(EBITDA {eb:,.0f} over {_eb_days}d x 365/{_eb_days})",
                "approx EBITDA annualized from a partial-period flow — no TTM/FY on file "
                "yet, assumes a flat run-rate (fincard.py-068).")
            card["flags"].append(
                f"debt_over_ebitda ANNUALIZED approx EBITDA from a {_eb_days}d partial-"
                f"period flow ({eb:,.0f} -> {_ann_eb:,.0f}/yr) — no TTM/FY on file yet; "
                f"treat as approximate (fincard.py-068).")
        else:
            put("debt_over_ebitda", td / eb, f"total_debt {td:,.0f} / approx EBITDA {eb:,.0f}")
    shp = S.get("shares_out", {}).get("points", [])
    if len(shp) >= 2 and F.get("shares_out", {}).get("asof"):
        base = shp[0]  # oldest available dei point; span stated in the formula
        span = _days(base["asof"], F["shares_out"]["asof"])
        if span >= 175 and base["value"]:
            _sh_now = F["shares_out"].get("dei_value", F["shares_out"]["value"])  # like for like
            put("share_count_change_pct",
                (_sh_now / base["value"] - 1) * 100,
                f"{_sh_now:,.0f} ({F['shares_out']['asof']}) vs "
                f"{base['value']:,.0f} ({base['asof']}) over {span} days",
                "positive = dilution, negative = net buybacks; span varies with dei history")

    _cik_tks = _cik_tickers(cik)
    _multi_ticker_cik = bool(_cik_tks) and len(_cik_tks) > 1
    px, sh = _price(tk), gv("shares_out")
    if px:
        card["price"] = {"value": px, "asof": now, "source": "finnhub quote"}

        # ADV (fincard.py-177, build 2026-09-08): average daily DOLLAR volume, for
        # STRATEGY-PROPOSAL-v3 SECTION 1's liquidity rule (position <= 1% of ADV) and
        # the coded pre-teardown gate's G3, neither of which had a figure to read.
        # avg_shares_per_day is Finnhub's own trailing average (see
        # _finnhub_avg_volume), not a same-day print — multiplying by TODAY's live
        # quote is an approximation (yesterday's shares at today's price), same
        # convention market_cap already uses (current price x a shares_out figure that
        # is itself dated).
        _adv_shares, _adv_window = _finnhub_avg_volume(tk)
        if _adv_shares:
            D["adv_usd"] = {
                "value": round(px * _adv_shares),
                "formula": f"price {px} x avg_daily_volume {_adv_shares:,.0f} sh "
                    f"({_adv_window} avg, Finnhub /stock/metric)",
                "note": "trailing average share volume x TODAY's price — an "
                    "approximation, not a same-day dollar figure",
                # structured sibling of the formula text (asks.py fincard.py-213,
                # pm 2026-09-14): safety.py's pre-trade liquidity gate reads a plain
                # numeric adv_shares, not a value it has to parse out of prose.
                "shares": round(_adv_shares)}
    # NON-PRIMARY SECURITY is now EVIDENCE-GATED, not assumed from ticker-list position
    # (fixed 2026-08-26, same-night regression): the original cut treated `_cik_tks[0]` as
    # "the" common ticker and suppressed market_cap/EV for every OTHER ticker at that CIK.
    # SEC's submissions API does not order tickers common-first — OmniAB (a currently-
    # researched name) registers ['OABIW', 'OABI'], warrant FIRST, so the naive rule flagged
    # OABI itself (the actual common stock) as non-primary and killed a market_cap that
    # matched Finnhub to the dollar ($677.5M both ways). Multi-class common (BATRA/BATRK/
    # BATRB) has the same problem the other direction — every class is legitimately common,
    # not one primary and N impostors. Now: always compute mc and cross-check against
    # Finnhub first; only attribute a REAL mismatch to non-primary-security status (and
    # suppress) when there's evidence (the ratio is actually off) rather than guessing from
    # array order alone.
    _non_primary = False
    if px and sh:
        mc = px * sh
        fh_mc = _finnhub_mktcap(tk)
        if fh_mc:
            # Finnhub counts cover shares only: after a penny-warrant add, compare like for
            # like, or every such card reads as a mismatch (and a multi-ticker one would be
            # suppressed as NON-PRIMARY)
            _cover_sh = F["shares_out"].get("dei_value") or sh
            ratio = px * _cover_sh / fh_mc
            fh_implied_price = fh_mc / _cover_sh
            card["cross_checks"]["market_cap_vs_finnhub"] = {
                "computed": round(mc), "finnhub": round(fh_mc), "ratio": round(ratio, 3),
                "fh_implied_price": round(fh_implied_price, 2), "ok": 0.9 <= ratio <= 1.1,
                **({"compared_on": f"cover count {_cover_sh:,.0f} (market_cap adds penny "
                                   f"warrants)"} if _cover_sh != sh else {})}
            if not (0.9 <= ratio <= 1.1) and _multi_ticker_cik:
                _non_primary = True
                card["flags"].append(
                    f"NON-PRIMARY SECURITY: CIK {cik} registers {len(_cik_tks)} tickers "
                    f"({', '.join(_cik_tks)}) and computed market cap ({mc / 1e9:.2f}B) "
                    f"disagrees with Finnhub ({fh_mc / 1e9:.2f}B) by more than a rounding — "
                    f"{tk}'s price against the CIK's dei:EntityCommonStockSharesOutstanding "
                    f"count is not a real number (quality.py-043, FTAIM forensic, "
                    f"2026-08-25; evidence-gated 2026-08-26 after the OABI false positive — "
                    f"see fincard.py comment). market_cap/EV/multiples NOT computed for "
                    f"{tk}. Price is still recorded above for reference.")
    if px and sh and not _non_primary:
        put("market_cap", mc, f"price {px} x shares_out {sh:,.0f} (asof {F['shares_out'].get('asof')})")
        if fh_mc:
            if not (0.9 <= ratio <= 1.1):
                # fh_implied_price (Finnhub's cached market cap / OUR OWN shares_out) lets
                # the reader tell the two candidate causes apart at a glance: close to the
                # live quote price -> our share count is the suspect (multi-class/stale
                # dei); far from it but a PLAUSIBLE past price -> Finnhub's /stock/profile2
                # market cap is just cached from an older quote (profile2 updates on a
                # slower cadence than /quote, the endpoint `px` itself comes from) and our
                # own price x shares figure is likely the correct one. Diagnosed 2026-08-20
                # against MRNA (fh_implied_price $63.0 vs live $174.38 after a large rally
                # — a stale-cache mismatch, not a share-count one).
                #
                # SPLIT DETECTION added 2026-08-25 (quality.py-043, SMXT forensic): SMXT
                # executed a 1-for-12 reverse split (Nevada cert. of change 2026-08-04,
                # effective ~2026-08-11) with no post-split 10-Q on file yet (NT 10-Q filed
                # 2026-08-17) — shares_out is a real, correctly-read dei fact that simply
                # PREDATES the split. Ratio read exactly 12.0, and the "multi-class shares"
                # message was actively wrong for this shape (no per-class dei fact exists
                # to rescue). Name the pattern when the ratio matches a common split factor.
                _split = ""
                for _n in (2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 15, 20, 25, 30, 40, 50):
                    if abs(ratio - _n) / _n < 0.05 or abs(ratio * _n - 1) < 0.05:
                        _split = (f" Ratio is within 5% of {_n}x — consistent with an "
                                  f"UN-REFLECTED STOCK SPLIT (shares_out asof "
                                  f"{F['shares_out'].get('asof')} likely predates a since-"
                                  f"filed split/reverse-split; check EDGAR for a recent 8-K "
                                  f"item 5.03/3.03) rather than multi-class shares.")
                        break
                card["flags"].append(
                    f"MARKET CAP MISMATCH: computed {mc / 1e9:.2f}B vs Finnhub {fh_mc / 1e9:.2f}B "
                    f"(Finnhub-implied price ${fh_implied_price:,.2f} vs live quote ${px:,.2f}) — "
                    "likely multi-class shares (dei counts one class) or stale share count if the "
                    "implied price is close to the live quote; likely Finnhub's cached "
                    "/stock/profile2 market cap lagging a price move if it is not." + _split +
                    " EV/multiples below inherit this error — resolve before using")
        nc = (D.get("net_cash") or {}).get("value")
        if nc is not None:
            _pref, _pref_asof = senior_preferred(F)
            ev = mc - nc + _pref
            put("enterprise_value", ev,
                f"market_cap {mc:,.0f} - net_cash {nc:,.0f}"
                + (f" + preferred_liq_pref {_pref:,.0f}" if _pref else ""),
                (f"preferred liquidation preference (asof {_pref_asof}) counted as a senior "
                 f"claim ahead of common (fincard.py-269)" if _pref else ""))

            # CASH CLAIM (fincard.py-162, COO 2026-09-06 / numbers 2026-09-08): EV above
            # is a balance-sheet snapshot; a dated cash outflow the SAME filing already
            # discloses (an accrued dividend now payable) is a known claim on that cash
            # no existing check looks at. ARI: EV 14,047,200 (1.6% of market_cap
            # 882,099,200 — the stock trades near its own stated net cash) with
            # dividends_payable 492,416,000 (39.7% of cash 1,239,480,000, the $3.75/sh
            # common dividend "payable July 15, 2026 to stockholders of record as of
            # June 30, 2026") — pro-forma EV comes to 675,785,200, 31.6x FCF against the
            # printed 0.66x. Every existing check passed (balance-sheet identity,
            # staleness guard, income identity); none of them look at whether a cash
            # figure feeding EV has a dated claim against it.
            # GATED ON EV COMPRESSION (abs(ev) < 25% of market_cap), not on the
            # dividends_payable/cash ratio alone: an unconditional cash-ratio flag tests
            # noisy — NHI (149% of a routine lean REIT cash balance) and O (47%) both
            # trip a bare ratio test while being ordinary REIT dividend cadence, the
            # exact "meaningful but not a defect" class this ask's own broader non-debt-
            # liabilities experiment already rejected (237 hits, tested 2026-09-06). What
            # made ARI different is that its EV was ALREADY compressed to a sliver of
            # market_cap before the claim was even considered — the shape where a cash-
            # leg error swings the MULTIPLE, not just the balance-sheet ratio. NHI and O
            # both carry net DEBT-scale EV (>> 25% of market_cap), so the same
            # dividends_payable ratio does not move their multiples the way it does ARI's.
            _dp = gv("dividends_payable")
            if (_dp and cash > 0 and _dp / cash >= 0.10
                    and mc > 0 and abs(ev) < 0.25 * mc):
                _pro_forma_cash = cash - _dp
                _pro_forma_ev = ev + _dp
                card["flags"].append(
                    f"CASH CLAIM: dividends_payable {_dp:,.0f}, {_dp / cash * 100:.0f}% "
                    f"of reported cash {cash:,.0f} (asof {F['cash'].get('asof')}), on an "
                    f"EV already compressed to {ev / mc * 100:.1f}% of market_cap"
                    + (f" (incl. preferred_liq_pref {_pref:,.0f})" if _pref else "") + " — "
                    f"pro-forma cash {_pro_forma_cash:,.0f}, pro-forma EV "
                    f"{_pro_forma_ev:,.0f} once paid. enterprise_value/ev_over_fcf below "
                    f"use REPORTED cash; re-derive with pro-forma EV before trusting the "
                    f"multiple, and check for an ADDITIONAL claim (e.g. a redeemed "
                    f"preferred) in the filing's subsequent-events note (fincard.py-162).")

            fcf = (D.get("fcf") or {}).get("value")
            if fcf and fcf > 0:
                # fincard.py-045 (quality.py-043, 2026-08-25): EV is a POINT-IN-TIME stock;
                # FCF from a single YTD period on file (no TTM/FY built yet — a newly-
                # registered issuer, e.g. MBGL HELD) is a PARTIAL-YEAR flow. Dividing the
                # two unannotated overstated MBGL's multiple ~2x (43.2x printed vs ~21.6x
                # true, on its 177,000,000 six-month FCF) with no flag anywhere on the card.
                # Annualize by the period's own day-count — named in the formula, never a
                # bare number — rather than either silently printing the wrong multiple or
                # refusing it outright.
                _cfo_f = F.get("cfo") or {}
                _cfo_days = (_days(_cfo_f["period_start"], _cfo_f["period_end"])
                             if _cfo_f.get("period_start") and _cfo_f.get("period_end") else None)
                if "single period on file" in (_cfo_f.get("period") or "") and _cfo_days:
                    _ann_fcf = fcf * 365.0 / _cfo_days
                    put("ev_over_fcf", ev / _ann_fcf,
                        f"EV {ev:,.0f} / FCF(annualized) {_ann_fcf:,.0f} (FCF {fcf:,.0f} over "
                        f"{_cfo_days}d x 365/{_cfo_days} — {_cfo_f.get('period')})",
                        "FCF is a partial-period (YTD, no TTM/FY on file yet) figure, "
                        "annualized by day-count so a point-in-time EV is not divided by a "
                        "partial-year flow (fincard.py-045). Re-derive once a full TTM/FY "
                        "is on file — this annualization assumes a flat run-rate.")
                    put("fcf_yield_pct", _ann_fcf / mc * 100,
                        f"FCF(annualized) {_ann_fcf:,.0f} / market_cap {mc:,.0f}",
                        "annualized from a partial-period FCF — see ev_over_fcf note")
                    card["flags"].append(
                        f"ev_over_fcf/fcf_yield_pct ANNUALIZED from a {_cfo_days}d partial-"
                        f"period FCF ({fcf:,.0f} -> {_ann_fcf:,.0f}/yr) — no TTM/FY on file "
                        f"yet; treat as approximate, assumes a flat run-rate (fincard.py-045).")
                else:
                    put("ev_over_fcf", ev / fcf, f"EV {ev:,.0f} / FCF {fcf:,.0f}")
                    put("fcf_yield_pct", fcf / mc * 100, f"FCF {fcf:,.0f} / market_cap {mc:,.0f}")
            if eb and eb > 0:
                _eb_days = _partial_period_days(F.get("dna"))
                if _eb_days:
                    _ann_eb = eb * 365.0 / _eb_days
                    put("ev_over_ebitda", ev / _ann_eb,
                        f"EV {ev:,.0f} / approx EBITDA(annualized) {_ann_eb:,.0f} "
                        f"(EBITDA {eb:,.0f} over {_eb_days}d x 365/{_eb_days})",
                        "approx EBITDA annualized from a partial-period flow — no TTM/FY "
                        "on file yet, assumes a flat run-rate (fincard.py-068).")
                    card["flags"].append(
                        f"ev_over_ebitda ANNUALIZED approx EBITDA from a {_eb_days}d "
                        f"partial-period flow ({eb:,.0f} -> {_ann_eb:,.0f}/yr) — no TTM/FY "
                        f"on file yet; treat as approximate (fincard.py-068).")
                else:
                    put("ev_over_ebitda", ev / eb, f"EV {ev:,.0f} / approx EBITDA {eb:,.0f}")
            if rev:
                _rev_days = _partial_period_days(F.get("revenue"))
                if _rev_days:
                    _ann_rev = rev * 365.0 / _rev_days
                    put("ev_over_revenue", ev / _ann_rev,
                        f"EV {ev:,.0f} / revenue(annualized) {_ann_rev:,.0f} "
                        f"(revenue {rev:,.0f} over {_rev_days}d x 365/{_rev_days})",
                        "revenue annualized from a partial-period flow — no TTM/FY on "
                        "file yet, assumes a flat run-rate (fincard.py-068).")
                    card["flags"].append(
                        f"ev_over_revenue ANNUALIZED revenue from a {_rev_days}d partial-"
                        f"period flow ({rev:,.0f} -> {_ann_rev:,.0f}/yr) — no TTM/FY on "
                        f"file yet; treat as approximate (fincard.py-068).")
                else:
                    put("ev_over_revenue", ev / rev, f"EV {ev:,.0f} / revenue {rev:,.0f}")
        if ni and ni > 0:
            _ni_days = _partial_period_days(F.get("net_income"))
            if _ni_days:
                _ann_ni = ni * 365.0 / _ni_days
                put("pe", mc / _ann_ni,
                    f"market_cap {mc:,.0f} / net_income(annualized) {_ann_ni:,.0f} "
                    f"(net_income {ni:,.0f} over {_ni_days}d x 365/{_ni_days})",
                    "net_income annualized from a partial-period flow — no TTM/FY on "
                    "file yet, assumes a flat run-rate (fincard.py-068).")
                card["flags"].append(
                    f"pe ANNUALIZED net_income from a {_ni_days}d partial-period flow "
                    f"({ni:,.0f} -> {_ann_ni:,.0f}/yr) — no TTM/FY on file yet; treat as "
                    f"approximate (fincard.py-068).")
            else:
                put("pe", mc / ni, f"market_cap {mc:,.0f} / net_income {ni:,.0f}")
        if gv("equity") and gv("equity") > 0:
            pf = F.get("preferred_liq_pref") or {}
            pref = pf.get("value") or 0
            if not (pf.get("asof") and (F.get("equity") or {}).get("asof")
                    and pf["asof"] >= F["equity"]["asof"] and 0 < pref < gv("equity")):
                pref = 0    # stale, absent, or nonsensical preference — don't subtract
            ce = gv("equity") - pref
            pref_txt = (f"(equity {gv('equity'):,.0f} - preferred liquidation preference "
                        f"{pref:,.0f})" if pref else f"equity {gv('equity'):,.0f}")
            note = ("common equity only — preferred liquidation preference removed"
                    if pref else "no preferred liquidation preference tagged as of the equity date")
            put("price_over_book", mc / ce, f"market_cap {mc:,.0f} / {pref_txt}", note)
            put("book_value_per_share", ce / sh, f"{pref_txt} / shares {sh:,.0f}", note)
            # TANGIBLE BOOK (fincard.py-141): book_value_per_share/price_over_book rest on
            # total equity with no goodwill/intangible adjustment — MBGL prints 0.62x book
            # while its balance sheet is 96% goodwill+intangibles and tangible book is
            # NEGATIVE. Same class as the TAX-DRIVEN EARNINGS check above: a derived
            # multiple that re-derives exactly and is still economically misleading unless
            # the card says what it rests on.
            gw, intang = gv("goodwill") or 0, gv("intangibles") or 0
            # a stale goodwill/intangibles tag must poison tangible_book LOUDLY, not
            # silently treat unknown-but-likely-nonzero as 0 — same DXC/net_cash lesson
            # as the debt_lt handling above: excluding a stale figure always flatters.
            stale_gi = ""
            for gk in ("goodwill", "intangibles"):
                gf = F.get(gk) or {}
                if gf.get("STALE") and gf.get("value"):
                    stale_gi += (f" {gk} tag STALE (last known {gf['value']:,.0f} at "
                                 f"{gf.get('asof')}) excluded —")
            if gw or intang or stale_gi:
                tb = ce - gw - intang
                put("tangible_book", tb,
                    f"{pref_txt} - goodwill {gw:,.0f} - intangibles {intang:,.0f}",
                    ("TANGIBLE BOOK UNRELIABLE:" + stale_gi.rstrip("—") +
                     " — may understate the deduction" if stale_gi else ""))
                put("tangible_book_per_share", tb / sh, f"tangible_book {tb:,.0f} / shares {sh:,.0f}")
                if stale_gi:
                    card["flags"].append(
                        "TANGIBLE BOOK UNRELIABLE:" + stale_gi.rstrip("—") +
                        " — tangible_book may understate the goodwill/intangible deduction "
                        "(fincard.py-141).")
                if (gw + intang) > 0.75 * ce:
                    card["flags"].append(
                        f"BOOK VALUE MOSTLY INTANGIBLE: goodwill {gw:,.0f} + intangibles "
                        f"{intang:,.0f} = {gw + intang:,.0f}, {(gw + intang) / ce * 100:.0f}% "
                        f"of common equity {ce:,.0f} — tangible_book is "
                        f"{'NEGATIVE ' if tb < 0 else ''}{tb:,.0f} (tangible_book_per_share "
                        f"{tb / sh:,.2f} vs book_value_per_share {ce / sh:,.2f}); "
                        f"price_over_book on total book may read cheap on a balance sheet "
                        f"with little tangible support (fincard.py-141).")
        bb, dv = ttm_vals.get("buybacks"), ttm_vals.get("dividends_paid")
        if bb:
            put("buyback_yield_pct", bb / mc * 100, f"buybacks {bb:,.0f} / market_cap {mc:,.0f}")
        if dv:
            put("dividend_yield_pct", dv / mc * 100, f"dividends_paid {dv:,.0f} / market_cap {mc:,.0f}")

        # REORG SUPPRESSION continued (fincard.py-235): net_cash is intentionally absent
        # from D above, and a `or 0` fallback would silently feed the DCF grid as if the
        # issuer held zero cash and zero debt — still wrong, just wrong in the other
        # direction. Skip the grid entirely rather than launder an unquotable net_cash
        # through a default. ruler_inputs() reads the same F/D the card is being built
        # from, so the grid here and the one the model pack recomputes from a stored card
        # are the same arithmetic (THE MECHANICAL RULER, below).
        if not _is_reorg:
            card["valuation"].update(mechanical_valuation(**ruler_inputs(card, price=px, shares=sh)))
    elif not _non_primary:
        card["flags"].append("no live price and/or shares_out — market-derived values skipped")
    # else: _non_primary already carries its own NON-PRIMARY SECURITY flag above — a second,
    # generic "no live price" flag here would misdescribe a card that has both.

    # One flag, not six. A filer with no us-gaap facts for the universal concepts is not
    # mis-mapped — it reports under a different taxonomy. Six identical "no XBRL tag found"
    # rows describe that badly and bury the actual cause, which is a DATA-SOURCE gap.
    _missing = [c for c in UNIVERSAL if c not in F]
    if len(_missing) >= 3:
        _ns = [k for k in (cf.get("facts") or {})
               if k not in ("us-gaap", "dei", "srt", "invest", "ecd", "ffd")]
        # An extension namespace is NOT a taxonomy. The first version of this check called
        # any non-standard namespace one, so TBCV — a SPAC with a `spac:` extension — was
        # reported as "reports under spac, not us-gaap", which is meaningless. Only
        # `ifrs-full` is an actual alternate accounting taxonomy.
        _tax = [n for n in _ns if n.startswith("ifrs")]
        card["flags"] = [f for f in card["flags"] if not f.endswith("no XBRL tag found")]
        if _tax:
            # OUT OF SCOPE, decided 2026-08-18 after measuring rather than assuming. An IFRS
            # tag map was considered and rejected: the only two IFRS names carded were SPOT,
            # a foreign private issuer that files 6-K/20-F and therefore has NO QUARTERLY
            # structured data at all — so a tag map would still not produce a usable card,
            # because every derived value in this book is TTM — and MDXH, whose last 10-Q was
            # 2025-08-28, a year stale. Neither is held, in the universe, or on the bench.
            # Building a second dictionary to maintain forever for two dead names is cost
            # without a reader.
            card["flags"].append(
                f"OUT OF SCOPE — IFRS filer ({', '.join(_tax)}). This book's number pipeline "
                f"is us-gaap + quarterly (10-Q/10-K) by design; foreign private issuers report "
                f"on 20-F/6-K, so there is no quarterly series to build TTM from even with a "
                f"tag map. Do not underwrite from this card. Reconsider only if a name we "
                f"actually want to own turns out to be an FPI.")
        elif _ns:
            card["flags"].append(
                f"CORE CONCEPTS MISSING: {len(_missing)} of the six every us-gaap filer must "
                f"report ({', '.join(_missing)}) are absent. The issuer tags heavily under its "
                f"own `{_ns[0]}:` namespace ({sum(1 for _ in _ns)} extension ns), which "
                f"companyfacts drops — but that is an EXTENSION, not a different accounting "
                f"taxonomy. Nothing derived here can be trusted.")
        else:
            card["flags"].append(
                f"NO USABLE FACTS: {len(_missing)} core us-gaap concepts missing "
                f"({', '.join(_missing)}) and no alternate taxonomy present. Nothing derived on "
                f"this card can be trusted.")

    # Always, on every card — not only when something was missing.
    _foot_check(card, F, gaap)

    # DISPLAY_ONLY asserts these concepts feed nothing. If that stops being true the silence
    # it buys becomes a hidden defect, so the claim verifies itself here rather than relying
    # on anyone remembering the doctrine.
    # Plain-string word boundary rather than a regex: `re` is deliberately not imported in
    # this module and adding an import to a file two other sessions co-edit is a wider blast
    # radius than this check is worth.
    _f = " ".join(str((v or {}).get("formula") or "") for v in card["derived"].values()).lower()
    for _sep in "()/-+,x":
        _f = _f.replace(_sep, " ")
    _f = f" {_f} "
    for _c in DISPLAY_ONLY:
        if f" {_c} " in _f:
            card["flags"].append(
                f"DOCTRINE BREACH: `{_c}` is DISPLAY_ONLY in fincard.py (staleness recorded, "
                f"not flagged) but a derived value on this card now consumes it. Remove it "
                f"from DISPLAY_ONLY — a concept that feeds a number must flag.")

    flow_end = (F.get("cfo") or F.get("revenue") or {}).get("latest_quarter_end") \
        or (F.get("cfo") or F.get("revenue") or {}).get("period", "")[-10:]
    bal = (F.get("cash") or {}).get("asof")
    if flow_end and bal and flow_end < bal:
        card["flags"].append(f"MIXED PERIODS: flow figures end {flow_end} but balance sheet is "
                             f"{bal} — multiples mix eras; note it when quoting them")
    return card


# ---------------------------------------------------------------- THE MECHANICAL RULER
# The reverse DCF and the DCF/share grid every card carries (2026-09-22 rebuild). Two defects
# fixed together, both live on every card before this:
#
#   1. DEBT COUNTED TWICE. The grid discounted LEVERED free cash flow (CFO − capex: interest
#      already paid) and then subtracted net debt as well. Levered FCF belongs to the equity
#      alone; subtracting the debt again charges for it twice. It is the VRRM lesson the primer
#      already records ($0.83 a share on the double count, ~$4.20 redone), and it was still live:
#      TDG read 19.3% growth priced in and a NEGATIVE value per share at 0% growth. Now the base
#      is UNLEVERED: FCF + interest × (1 − tax), valued as the whole business, then net debt
#      comes off ONCE.
#   2. TWO DISCOUNT RATES ON ONE SCREEN. The grid used 10%; EPV and ROIC (research/quality.py,
#      research/models.py) use the 9% house WACC. The only argument for 10% was that it sat
#      nearer a cost of EQUITY, which is what levered cash flow is discounted at — and with an
#      unlevered base the right rate is the cost of capital. One rate now: WACC below, the same
#      9% the rest of the desk uses (tests/test_valuation_ruler.py pins the three equal).
#
# Field names and shapes are unchanged (market_implied_fcf_growth_pct, dcf_value_per_share_at_
# growth, _assumptions); `ruler` is added beside them with the inputs and their arithmetic.
WACC = 0.09            # the house cost of capital: research/quality.py WACC, research/models.py WACC
TERMINAL_G = 0.025
HORIZON_Y = 10
TAX_DEFAULT = 0.23     # research/models.py TAX — the fallback when the effective rate is not on file
LADDER = (-0.05, 0.0, 0.05, 0.10, 0.15)


def _year_of(fig):
    """(value, days) for a flow figure: the value scaled to a year when it is a single partial
    period (fincard.py-045's rule), else as filed with days None. (None, None) if absent/STALE."""
    if not isinstance(fig, dict) or fig.get("value") is None or fig.get("STALE"):
        return None, None
    d = _partial_period_days(fig)
    return (fig["value"] * 365.0 / d, d) if d else (fig["value"], None)


def ruler_inputs(card, price=None, shares=None):
    """Everything the ruler needs, read off a card — at build time (F/D as they are being
    written) or from a stored card (the model pack, so a fix reaches every card tonight
    instead of as each one is rebuilt). ONE reader, so both are the same arithmetic."""
    F, D = card.get("figures") or {}, card.get("derived") or {}
    px = price if price is not None else (card.get("price") or {}).get("value")
    sh = shares if shares is not None else (F.get("shares_out") or {}).get("value")
    fcf = (D.get("fcf") or {}).get("value")
    fcf_days = _partial_period_days(F.get("cfo")) if fcf is not None else None
    if fcf is not None and fcf_days:
        fcf = fcf * 365.0 / fcf_days
    inter, int_days = _year_of(F.get("interest_expense"))
    tax, pre = F.get("tax") or {}, F.get("pretax_income") or {}
    rate, basis = None, "default"
    if (tax.get("value") is not None and (pre.get("value") or 0) > 0 and not tax.get("STALE")
            and not pre.get("STALE") and _same_period(tax, pre)):
        rate, basis = min(max(tax["value"] / pre["value"], 0.0), 0.45), "effective"
    return {"price": px, "shares": sh, "fcf": fcf, "fcf_days": fcf_days,
            "net_cash": (D.get("net_cash") or {}).get("value"), "interest": inter,
            "preferred": senior_preferred(F)[0],
            "interest_days": int_days, "tax_rate": TAX_DEFAULT if rate is None else rate,
            "tax_basis": basis}


def mechanical_valuation(price, shares, fcf, net_cash, interest=None, tax_rate=TAX_DEFAULT,
                         fcf_days=None, interest_days=None, tax_basis="default", preferred=0):
    """The ruler: reverse DCF (growth the price already pays for) and value per share across a
    growth ladder, on UNLEVERED free cash flow at the house WACC, net debt subtracted once.

    Returns the card's `valuation` fields, or {} when the base cash flow is not positive — a
    DCF of a cash-burning business is not a low number, it is not a number (the card then has
    no valuation, as before; the model pack says "not applicable" with the FCF). A missing
    interest line (most net-cash names carry none) leaves FCF as filed, and the note says so."""
    sys.path.insert(0, str(ENGINE / "valuation"))
    import toolkit
    if not (price and shares) or fcf is None:
        return {}
    nc = net_cash or 0.0                         # a bank has no net_cash by design: counted as 0, as before
    notes = []
    if preferred:
        # fincard.py-269: a live preferred is paid before common — the bridge from the whole
        # business to a COMMON share subtracts it with the debt, once
        nc -= preferred
        notes.append(f"preferred {preferred/1e6:,.0f}M subtracted with net debt")
    if interest is not None and interest <= 0:
        # SRPT tags a NEGATIVE interest line (net interest income): there is no debt cost to add
        # back, and subtracting it would push the base below the FCF it came from
        notes.append(f"interest line is {interest/1e6:,.0f}M — net income, not a cost — nothing added back")
        interest = None
    shield = (interest or 0.0) * (1 - tax_rate)
    base = fcf + shield
    if base <= 0:
        return {}
    if fcf_days:
        notes.append(f"FCF annualised from {fcf_days}d")
    if interest:
        notes.append(f"interest {interest/1e6:,.0f}M" + (f" (annualised from {interest_days}d)" if interest_days else "")
                     + f" × (1 − {tax_rate:.0%} {tax_basis} tax) = {shield/1e6:,.0f}M added back")
    elif not notes:
        notes.append("no interest line on the card — FCF used as filed")
    V = {}
    V["ruler"] = {"basis": "unlevered FCF (FCF + interest × (1 − tax)), net debt subtracted once",
                  "fcf": round(fcf), "interest": (round(interest) if interest else None),
                  "tax_rate": round(tax_rate, 4), "base_fcf": round(base), "net_cash": round(net_cash or 0.0),
                  "preferred": round(preferred) if preferred else None,
                  "discount_rate": WACC, "terminal_growth": TERMINAL_G, "years": HORIZON_Y,
                  "formula": f"FCF {fcf/1e6:,.0f}M + {shield/1e6:,.0f}M = unlevered {base/1e6:,.0f}M; "
                             + "; ".join(notes)}
    V["_assumptions"] = (f"MECHANICAL: {HORIZON_Y}y horizon, {WACC:.0%} discount (the house WACC), "
                         f"{TERMINAL_G:.1%} terminal growth, base = UNLEVERED TTM FCF (FCF + interest "
                         f"× (1 − tax)) valued as the whole business, net debt subtracted once. "
                         f"A ruler for sanity, never a thesis.")
    try:
        r = toolkit.reverse_dcf(price, shares, base, WACC, TERMINAL_G, HORIZON_Y, net_cash=nc)
        V["market_implied_fcf_growth_pct"] = round(r["implied_growth"] * 100, 2)
    except Exception as e:
        V["reverse_dcf_error"] = str(e)[:80]
    grid = {}
    for g in LADDER:
        try:
            out = toolkit.dcf([base * (1 + g) ** y for y in range(1, HORIZON_Y + 1)],
                              WACC, TERMINAL_G, net_cash=nc, shares=shares)
            ps = out.get("per_share")
            grid[f"{g * 100:+.0f}%"] = round(ps, 2) if ps else None
        except Exception:
            grid[f"{g * 100:+.0f}%"] = None
    V["dcf_value_per_share_at_growth"] = grid
    return V


def valuation_from_card(card, price=None, shares=None):
    """The ruler recomputed from a STORED card — what the model pack shows, so a card built
    before 2026-09-22 (levered, 10%) reads on today's basis without waiting for its rebuild.
    Empty for a reorg card (net_cash is unquotable there — see build())."""
    if any(str(f).startswith("IN REORG") for f in card.get("flags") or []):
        return {}
    return mechanical_valuation(**ruler_inputs(card, price=price, shares=shares))


WRDS_TOL = 0.01    # 1%: Compustat's millions-to-three-decimals is exact to $1,000


def wrds_check(card, fundq, file_ask=True):
    """The WRDS DIVERGENCE stage (fincard.py-168, PM split 2026-09-14: numbers owns the
    comparison, build owns the pull). Compustat comp.fundq against the card, four legs:

      cash      cheq (Compustat's cash AND short-term investments) vs card cash + st_investments.
                ONE-SIDED: cheq >= ours files nothing — Compustat sweeping in restricted cash
                or a longer-dated bucket is a mapping difference (the 09-05/06 probes' two
                misses were exactly that), while cheq BELOW ours says the card may carry cash
                the filer never reported as such.
      assets    atq vs total_assets.
      revenue   revtq summed over the four quarters ending datadate vs the card's TTM revenue.
      net inc.  niq summed the same way vs the card's TTM net_income (both parent-only).

    `fundq` is the pull's rows (newest first, the shape industry_watch stores) or a single row.
    A leg compares only when both sides are for the SAME date/window — a card built before the
    quarter Compustat has is a timing gap, not a divergence. Values are quoted both ways in
    the ask. NEVER writes to the card: WRDS is licensed, cross-check-only (ToU, 2026-09-07).
    Returns {ticker, datadate, legs, divergent, ask}; ask is the filed id, a dedupe hit, or None."""
    rows = [fundq] if isinstance(fundq, dict) else list(fundq or [])
    rows = sorted((r for r in rows if r and r.get("datadate")),
                  key=lambda r: str(r["datadate"])[:10], reverse=True)
    tk = (card or {}).get("ticker") or (rows[0].get("tic") if rows else None)
    out = {"ticker": tk, "datadate": None, "legs": {}, "divergent": [], "ask": None}
    if not rows or not card:
        return out
    F = card.get("figures") or {}
    r0 = rows[0]
    dd = str(r0["datadate"])[:10]
    out["datadate"] = dd

    def val(name):
        f = F.get(name) or {}
        return None if f.get("STALE") else f.get("value")

    def leg(name, ours, theirs, one_sided=False, why=""):
        if ours is None or theirs is None:
            out["legs"][name] = {"skipped": why or "missing on one side"}
            return
        diff = (ours - theirs) / abs(theirs) if theirs else None
        bad = diff is not None and (diff > WRDS_TOL if one_sided else abs(diff) > WRDS_TOL)
        out["legs"][name] = {"ours": ours, "compustat": theirs,
                             "diff_pct": round(diff * 100, 2) if diff is not None else None,
                             "divergent": bool(bad)}
        if bad:
            out["divergent"].append(name)

    def m(r, k):
        v = r.get(k)
        try:
            return None if v is None or v != v else float(v) * 1e6     # NaN-safe, $M -> $
        except (TypeError, ValueError):
            return None

    bs_asof = (F.get("total_assets") or F.get("cash") or {}).get("asof")
    if bs_asof == dd:
        cash = val("cash")
        sti = (val("st_investments") or 0) if (F.get("st_investments") or {}).get("asof") == dd else 0
        leg("cash", None if cash is None else cash + sti, m(r0, "cheq"), one_sided=True)
        leg("total_assets", val("total_assets"), m(r0, "atq"))
    else:
        for n in ("cash", "total_assets"):
            out["legs"][n] = {"skipped": f"card balance sheet {bs_asof} vs Compustat {dd}"}

    four = rows[:4]
    span = (_days(str(four[-1]["datadate"])[:10], dd) if len(four) == 4 else None)
    for name, col in (("revenue", "revtq"), ("net_income", "niq")):
        f = F.get(name) or {}
        ttm_ok = (f.get("period_end") == dd and f.get("period_start")
                  and 350 <= _days(f["period_start"], f["period_end"]) <= 380)
        vals = [m(r, col) for r in four]
        if not (span and 250 <= span <= 300 and None not in vals):
            out["legs"][name] = {"skipped": "fewer than four consecutive Compustat quarters"}
        elif not ttm_ok:
            out["legs"][name] = {"skipped": f"card {name} is not a TTM ending {dd} "
                                            f"({f.get('period') or 'absent'})"}
        else:
            leg(name, val(name), sum(vals))

    if out["divergent"] and file_ask:
        tag = f"wrds_check:{tk}@{dd}"
        try:
            sys.path.insert(0, str(ENGINE / "agent"))
            import asks
            dup = next((a["id"] for a in asks.load().get("asks", [])
                        if a.get("status") == "open" and tag in (a.get("tags") or [])), None)
            if dup:
                out["ask"] = dup
            else:
                both = "; ".join(
                    f"{n}: card {out['legs'][n]['ours']:,.0f} vs Compustat "
                    f"{out['legs'][n]['compustat']:,.0f} ({out['legs'][n]['diff_pct']:+.2f}%)"
                    for n in out["divergent"])
                out["ask"] = asks.add(
                    "numbers", f"WRDS divergence on {tk} at {dd}: {both}. Find which side is "
                    f"wrong in the filing; fix the card's tag map if it is ours.",
                    by="numbers", about="_engine/valuation/fincard.py", tags=("wrds_check", tag),
                    why="fincard.wrds_check (fincard.py-168): Compustat comp.fundq disagrees "
                        "with the card by more than 1% on the same date/window",
                    repro=f"python3 _engine/valuation/fincard.py wrds-check {tk}")
        except Exception as e:
            out["ask"] = f"ask not filed: {type(e).__name__}: {str(e)[:80]}"
    return out


def _wrds_check_cli(a):
    """fincard.py wrds-check TICKER [--dry] — re-run the check on the last stored pull
    (warehouse/industry/wrds/<TK>.json, written by industry_watch.wrds_stage). No WRDS call."""
    if len(a) < 2:
        sys.exit("usage: fincard.py wrds-check TICKER [--dry]")
    tk_ = a[1].upper()
    pull = ENGINE / "warehouse" / "industry" / "wrds" / f"{tk_}.json"
    if not pull.exists():
        sys.exit(f"wrds-check: no stored pull at {pull}")
    sys.path.insert(0, str(ENGINE / "valuation"))
    import query
    card, _src = query.find_card(tk_)
    r = wrds_check(card, json.loads(pull.read_text()).get("fundq") or [],
                   file_ask="--dry" not in a)
    print(json.dumps(r, indent=1, default=str))


def _manual_cli(a):
    """fincard.py-195: a coded route for a PM dollar/share-count correction into MANUAL,
    so the fix is a scripted JSON write (data/manual_overrides.json — a companion to this
    module, always in sync with the build) instead of a hand-edit to a 2,900-line module.
    usage: fincard.py manual TICKER FIELD VALUE --period-end YYYY-MM-DD --quote Q --doc D
                              [--period P] [--formula F]
    """
    if len(a) < 4:
        sys.exit("usage: fincard.py manual TICKER FIELD VALUE --period-end YYYY-MM-DD "
                  "--quote Q --doc D [--period P] [--formula F]")
    tk_, field, value_s, rest = a[1].upper(), a[2], a[3], a[4:]

    def opt(name, required=True, default=None):
        if f"--{name}" in rest:
            return rest[rest.index(f"--{name}") + 1]
        if required:
            sys.exit(f"manual: --{name} is required")
        return default

    period_end = opt("period-end")
    quote = opt("quote")
    doc = opt("doc")
    period = opt("period", required=False) or f"instant {period_end}"
    formula = opt("formula", required=False)
    known = set(FLOW) | set(INSTANT) | {"shares_out"}
    if field not in known:
        sys.exit(f"manual: unknown field {field!r} — not in FLOW, INSTANT, or shares_out")
    try:
        value = float(value_s) if "." in value_s else int(value_s)
    except ValueError:
        sys.exit(f"manual: {value_s!r} is not a number")

    data = {}
    if MANUAL_OVERRIDES_FILE.exists():
        try:
            data = json.loads(MANUAL_OVERRIDES_FILE.read_text())
        except (json.JSONDecodeError, OSError):
            data = {}
    entry = {"value": value, "period": period, "period_end": period_end,
             "quote": quote, "doc": doc, "entered": dt.date.today().isoformat()}
    if formula:
        entry["formula"] = formula
    data.setdefault(tk_, {})[field] = entry
    MANUAL_OVERRIDES_FILE.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n")
    print(f"manual: {tk_}.{field} = {value:,} ({period_end}) -> {MANUAL_OVERRIDES_FILE}")

    def fig(c, name):
        v = (c or {}).get("derived", {}).get(name) or (c or {}).get("figures", {}).get(name)
        return v.get("value") if isinstance(v, dict) else None

    card_path = ENGINE / "agent" / "names" / tk_ / "fincard.json"
    before = json.loads(card_path.read_text()) if card_path.exists() else None
    card = build(tk_)
    if card_path.parent.exists():
        card_path.write_text(json.dumps(card, indent=1))
        print(f"manual: rebuilt {card_path}")
    changed = False
    for k in ("shares_out", "market_cap", "ev", "net_cash", "debt_lt", "total_debt"):
        b, n = fig(before, k), fig(card, k)
        if b != n:
            changed = True
            print(f"  {k}: {b!r} -> {n!r}")
    if not changed:
        print("  (no figures on the standard watch list changed — inspect the card directly)")


if __name__ == "__main__":
    from argvguard import check_argv, POS   # an unknown argument is exit 2 (ENGINE is on the path)
    a = check_argv(sys.argv[1:], {
        "manual": {POS: 3, "--period-end": 1, "--quote": 1, "--doc": 1, "--period": 1, "--formula": 1},
        "wrds-check": {POS: 1, "--dry": 0},
        "*": {"--cik": 1, "--out": 1},          # fincard.py TICKER [--cik N] [--out FILE]
    }, prog="fincard.py")
    if a[0] == "manual":
        _manual_cli(a)
        sys.exit(0)
    if a[0] == "wrds-check":
        _wrds_check_cli(a)
        sys.exit(0)
    cik = a[a.index("--cik") + 1] if "--cik" in a else None
    card = build(a[0], cik)
    js = json.dumps(card, indent=1)
    if "--out" in a:
        Path(a[a.index("--out") + 1]).write_text(js)
        print(f"fincard: {a[0].upper()} -> {a[a.index('--out') + 1]} "
              f"({len(card['figures'])} figures, {len(card['derived'])} derived, "
              f"{len(card['flags'])} flags)")
    else:
        print(js)
