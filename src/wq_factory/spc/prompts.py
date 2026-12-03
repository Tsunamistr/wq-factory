"""Prompt text builders and the field schema SPC expects.

The live API (verified 2026-12) requires ``sampleOutput`` to be a JSON
**array** of objects with these keys:

    company_name, ticker, isin, mic, confidence_score,
    investment_horizon, return_prediction

The old ``{"ISIN|MIC": score}`` dict format is rejected. ``modelFamily``
takes the full model id (for example ``gpt-4o``), not the family name.
"""

from __future__ import annotations

import json
from typing import Any

SAMPLE_FIELDS = (
    "company_name",
    "ticker",
    "isin",
    "mic",
    "confidence_score",
    "investment_horizon",
    "return_prediction",
)

CONFIDENCE_RANGE = (-1.0, 1.0)

# Well-known ISIN/MIC pairs used as safe sample-output anchors. The platform
# validates the ISIN checksum, so agents must not invent identifiers.
CURATED_INSTRUMENTS: tuple[dict[str, Any], ...] = (
    {"company_name": "Apple Inc", "ticker": "AAPL", "isin": "US0378331005", "mic": "XNAS"},
    {"company_name": "Microsoft Corp", "ticker": "MSFT", "isin": "US5949181045", "mic": "XNAS"},
    {"company_name": "NVIDIA Corp", "ticker": "NVDA", "isin": "US67066G1040", "mic": "XNAS"},
    {"company_name": "Amazon.com Inc", "ticker": "AMZN", "isin": "US0231351067", "mic": "XNAS"},
    {"company_name": "Alphabet Inc Class A", "ticker": "GOOGL", "isin": "US02079K3059", "mic": "XNAS"},
    {"company_name": "Meta Platforms Inc", "ticker": "META", "isin": "US30303M1027", "mic": "XNAS"},
    {"company_name": "Tesla Inc", "ticker": "TSLA", "isin": "US88160R1014", "mic": "XNAS"},
    {"company_name": "Johnson & Johnson", "ticker": "JNJ", "isin": "US4781601046", "mic": "XNYS"},
    {"company_name": "Exxon Mobil Corp", "ticker": "XOM", "isin": "US30231G1022", "mic": "XNYS"},
    {"company_name": "Procter & Gamble Co", "ticker": "PG", "isin": "US7427181091", "mic": "XNYS"},
    {"company_name": "Visa Inc", "ticker": "V", "isin": "US92826C8394", "mic": "XNYS"},
    {"company_name": "UnitedHealth Group Inc", "ticker": "UNH", "isin": "US91324P1021", "mic": "XNYS"},
    {"company_name": "Home Depot Inc", "ticker": "HD", "isin": "US4370761029", "mic": "XNYS"},
    {"company_name": "Coca-Cola Co", "ticker": "KO", "isin": "US1912161007", "mic": "XNYS"},
    {"company_name": "Cisco Systems Inc", "ticker": "CSCO", "isin": "US17275R1023", "mic": "XNAS"},
    {"company_name": "Intel Corp", "ticker": "INTC", "isin": "US4581401001", "mic": "XNAS"},
    {"company_name": "Advanced Micro Devices", "ticker": "AMD", "isin": "US0079031078", "mic": "XNAS"},
    {"company_name": "Oracle Corp", "ticker": "ORCL", "isin": "US68389X1054", "mic": "XNYS"},
    {"company_name": "Adobe Inc", "ticker": "ADBE", "isin": "US00724F1012", "mic": "XNAS"},
    {"company_name": "Salesforce Inc", "ticker": "CRM", "isin": "US79466L3024", "mic": "XNYS"},
    {"company_name": "Netflix Inc", "ticker": "NFLX", "isin": "US64110L1061", "mic": "XNAS"},
    {"company_name": "Walt Disney Co", "ticker": "DIS", "isin": "US2546871060", "mic": "XNYS"},
    {"company_name": "Bank of America Corp", "ticker": "BAC", "isin": "US0605051046", "mic": "XNYS"},
    {"company_name": "Walmart Inc", "ticker": "WMT", "isin": "US9311421039", "mic": "XNYS"},
    {"company_name": "Pfizer Inc", "ticker": "PFE", "isin": "US7170811035", "mic": "XNYS"},
    {"company_name": "Merck & Co Inc", "ticker": "MRK", "isin": "US58933Y1055", "mic": "XNYS"},
    {"company_name": "AT&T Inc", "ticker": "T", "isin": "US00206R1023", "mic": "XNYS"},
    {"company_name": "Chevron Corp", "ticker": "CVX", "isin": "US1667641005", "mic": "XNYS"},
    {"company_name": "Abbott Laboratories", "ticker": "ABT", "isin": "US0028241000", "mic": "XNYS"},
    {"company_name": "McDonald's Corp", "ticker": "MCD", "isin": "US5801351017", "mic": "XNYS"},
    {"company_name": "Nike Inc", "ticker": "NKE", "isin": "US6541061031", "mic": "XNYS"},
    {"company_name": "Texas Instruments Inc", "ticker": "TXN", "isin": "US8825081040", "mic": "XNAS"},
    {"company_name": "Qualcomm Inc", "ticker": "QCOM", "isin": "US7475251036", "mic": "XNAS"},
    {"company_name": "Honeywell International", "ticker": "HON", "isin": "US4385161066", "mic": "XNYS"},
    {"company_name": "United Parcel Service", "ticker": "UPS", "isin": "US9113121068", "mic": "XNYS"},
    {"company_name": "Caterpillar Inc", "ticker": "CAT", "isin": "US1491231015", "mic": "XNYS"},
    {"company_name": "Boeing Co", "ticker": "BA", "isin": "US0970231058", "mic": "XNYS"},
    {"company_name": "Goldman Sachs Group", "ticker": "GS", "isin": "US38141G1040", "mic": "XNYS"},
    {"company_name": "ASML Holding NV", "ticker": "ASML", "isin": "NL0010273215", "mic": "XAMS"},
    {"company_name": "SAP SE", "ticker": "SAP", "isin": "DE0007164600", "mic": "XETR"},
    {"company_name": "Siemens AG", "ticker": "SIE", "isin": "DE0007236101", "mic": "XETR"},
    {"company_name": "LVMH", "ticker": "MC", "isin": "FR0000121014", "mic": "XPAR"},
    {"company_name": "TotalEnergies SE", "ticker": "TTE", "isin": "FR0000120271", "mic": "XPAR"},
    {"company_name": "Sanofi", "ticker": "SAN", "isin": "FR0000120578", "mic": "XPAR"},
    {"company_name": "Nestle SA", "ticker": "NESN", "isin": "CH0038863350", "mic": "XSWX"},
    {"company_name": "Novartis AG", "ticker": "NOVN", "isin": "CH0012005267", "mic": "XSWX"},
    {"company_name": "Roche Holding AG", "ticker": "ROG", "isin": "CH0012032048", "mic": "XSWX"},
    {"company_name": "AstraZeneca PLC", "ticker": "AZN", "isin": "GB0009895292", "mic": "XLON"},
    {"company_name": "Shell PLC", "ticker": "SHEL", "isin": "GB00BP6MXD84", "mic": "XLON"},
    {"company_name": "HSBC Holdings PLC", "ticker": "HSBA", "isin": "GB0005405286", "mic": "XLON"},
    {"company_name": "Unilever PLC", "ticker": "ULVR", "isin": "GB00B10RZP78", "mic": "XLON"},
    {"company_name": "BP PLC", "ticker": "BP", "isin": "GB0007980591", "mic": "XLON"},
    {"company_name": "Toyota Motor Corp", "ticker": "7203", "isin": "JP3633400001", "mic": "XTKS"},
    {"company_name": "Sony Group Corp", "ticker": "6758", "isin": "JP3435000009", "mic": "XTKS"},
    {"company_name": "Keyence Corp", "ticker": "6861", "isin": "JP3236200006", "mic": "XTKS"},
    {"company_name": "Mitsubishi UFJ Financial", "ticker": "8306", "isin": "JP3902900004", "mic": "XTKS"},
    {"company_name": "Nintendo Co Ltd", "ticker": "7974", "isin": "JP3756600007", "mic": "XTKS"},
    {"company_name": "Tencent Holdings Ltd", "ticker": "0700", "isin": "KYG875721634", "mic": "XHKG"},
    {"company_name": "Alibaba Group Holding", "ticker": "9988", "isin": "KYG017191142", "mic": "XHKG"},
    {"company_name": "AIA Group Ltd", "ticker": "1299", "isin": "HK0000069689", "mic": "XHKG"},
    {"company_name": "Hong Kong Exchanges & Clearing", "ticker": "0388", "isin": "HK0388045442", "mic": "XHKG"},
)

REQUIRED_OUTPUT_SCHEMA = """[
  {
    "company_name": "string, the listed company name",
    "ticker": "string, exchange ticker without suffix",
    "isin": "string, 12-character ISIN that passes the checksum",
    "mic": "string, 4-letter MIC of the exchange, e.g. XNAS, XNYS, XETR, XTKS, XHKG",
    "confidence_score": "float in [-1.0, 1.0]; positive means long, negative means short",
    "investment_horizon": "integer number of trading days, >= 1",
    "return_prediction": "float >= 0.0, expected absolute return over the horizon; direction comes from confidence_score"
  }
]"""

PROMPT_TEMPLATE = """# ROLE
You are a systematic equity portfolio manager producing one machine-readable
signal per run. You have no memory between runs, so every run must be fully
specified by this prompt.

# TASK
{task}

# INFORMATION
Search the web for the most recent public information before scoring. Do not
rely on your training data for prices, estimates, or corporate events. If a
company has no recent information, exclude it instead of guessing.

# UNIVERSE
{universe}
Select between {min_names} and {max_names} liquid names. Only include names
whose exchange you can name precisely.

# SCORING RULES
{criteria}
- Use the same rules for every name, in the same order, every run.
- Prefer fewer, cleaner signals over a long checklist.
- confidence_score must reflect conviction after ranking all candidates.

# OUTPUT FORMAT
Return ONLY a JSON array. No markdown fences, no prose, no comments, no trailing
commas. Each element must match this schema exactly:

{output_schema}

Constraints:
- confidence_score in [-1.0, 1.0], positive long, negative short, 0 to skip.
- investment_horizon is an integer number of trading days, at least 1.
- isin must be the real, checksum-valid ISIN of the listed instrument.
- return_prediction is a non-negative expected return magnitude; direction
  comes from confidence_score, so a short has a negative score and a positive
  return_prediction.
- Return at least {min_names} elements.

# STABILITY
Use the lowest temperature or equivalent reproducibility setting. Apply the
ranking deterministically: ties broken by ticker alphabetically. A repeated run
on the same day with the same inputs should produce the same names and nearly
the same scores.

# EXCLUSIONS
{exclusions}
"""


def build_prompt(
    *,
    task: str,
    universe: str = "Global developed-market large caps.",
    criteria: list[str] | None = None,
    exclusions: list[str] | None = None,
    min_names: int = 20,
    max_names: int = 50,
) -> str:
    rules = criteria or [
        "Rank candidates by the strength of the signal described in TASK.",
        "Keep only names with complete information.",
    ]
    excluded = exclusions or [
        "No index products, ETFs, or funds.",
        "No companies with a pending merger or delisting announcement.",
    ]
    text = PROMPT_TEMPLATE.format(
        task=task.strip(),
        universe=universe.strip(),
        criteria="\n".join(f"- {rule}" for rule in rules),
        exclusions="\n".join(f"- {rule}" for rule in excluded),
        output_schema=REQUIRED_OUTPUT_SCHEMA,
        min_names=int(min_names),
        max_names=int(max_names),
    )
    return text.strip()


def build_sample_output(
    names: list[dict[str, Any]] | None = None,
    *,
    limit: int = 5,
) -> str:
    """Build a valid sampleOutput JSON string."""
    rows = []
    for item in (names or list(CURATED_INSTRUMENTS))[:limit]:
        rows.append(
            {
                "company_name": item["company_name"],
                "ticker": item["ticker"],
                "isin": item["isin"],
                "mic": item["mic"],
                "confidence_score": round(float(item.get("confidence_score", 0.5)), 4),
                "investment_horizon": int(item.get("investment_horizon", 20)),
                "return_prediction": round(float(item.get("return_prediction", 0.02)), 4),
            }
        )
    return json.dumps(rows, ensure_ascii=False)


def instrument_hint(count: int = 12) -> str:
    """A short list of safe ISINs the designer agent may reuse in samples."""
    rows = list(CURATED_INSTRUMENTS)[: max(1, count)]
    return "\n".join(
        f'- {row["ticker"]}: isin={row["isin"]}, mic={row["mic"]}, {row["company_name"]}'
        for row in rows
    )
