# Factor data

fafnir stores the output of a daily equity factor model and serves it through `duk`:
what each US common stock was exposed to at every close since 1999, what each factor
returned the next session, what was left over, and how the two co-move. Use it to
explain a portfolio's return, measure its risk, or test a new signal net of the known
ones.

[`fu`](https://github.com/rtrimble13/fu) computes the model, `us_equity_v1`; fafnir
supplies its inputs, checks and stores its output, and serves it. This page says what is
stored and how to read it. How each number is computed is fu's
[methodology](https://github.com/rtrimble13/fu/blob/main/docs/methodology.md).

- [What is stored](#what-is-stored)
- [Timing, units and signs](#timing-units-and-signs)
- [Name the model version](#name-the-model-version)
- [From the command line](#from-the-command-line)
- [From Python: explain a stock's return](#from-python-explain-a-stocks-return)
- [From Python: forecast a stock's risk](#from-python-forecast-a-stocks-risk)
- [Over the API and MCP](#over-the-api-and-mcp)
- [Limitations of the inputs](#limitations-of-the-inputs)
- [Where to read more](#where-to-read-more)

## What is stored

A model version has one market factor, 26 industries and 14 styles (size, beta,
momentum, value and so on; `duk factor models` lists them). For each version and session:

| What | Read with | One row per |
|---|---|---|
| **Exposures**: how much of each factor a stock has. The final exposure, the one before orthogonalization, and whether it was imputed; the industry; whether the stock was in the estimation universe (ESTU), the liquid stocks the regression is run on | `duk factor exposures` | stock and close |
| **Raw descriptors**: the characteristics the exposures are made from (book-to-price, a year's return), before any standardizing | `duk factor exposures --raw` | stock and close |
| **Factor returns**, with standard errors and t-statistics | `duk factor returns` | factor and session |
| **Specific returns and risk**: the part of a stock's return the factors do not explain, and its forecast volatility | `duk factor specific` | stock and session |
| **Factor covariance** | `duk factor covariance` | factor pair and close |
| **Index levels**: each factor's returns compounded from 100 | `duk factor indices` | factor and session |
| **Diagnostics**, with the thresholds they breached | `duk factor diagnostics` | statistic |
| **Runs**: the fu version, commit and configuration behind every value | `duk factor runs` | run |

Stock-level data is in Parquet files that fafnir registers and `duk` opens; the rest is
in PostgreSQL. Every column of both is in the data dictionary: the
[views](data_dictionary.md#the-factor-platforms-views-views) and the
[Parquet files](data_dictionary.md#the-factor-store-parquet-files-under-factor-store_dir).

## Timing, units and signs

**An exposure dated `d` is known at the close of `d`, and explains the return of the
next session.** For a stock `n` on session `t`:

```text
total_return(n, t) = market(t) + industry of n(t)
                     + sum over styles: exposure(n, t-1) x factor_return(style, t)
                     + specific_return(n, t)
```

So join exposures to returns one session apart. Joining them on the same date uses the
close to explain the day that produced it, which is look-ahead, and nothing warns you:
the numbers only look better than they should. [The example below](#from-python-explain-a-stocks-return)
does it correctly.

| Value | Dated | Units |
|---|---|---|
| Exposure | the close it is known at | standard deviations from the market. On the ESTU, the cap-weighted mean is 0 and the standard deviation 1 |
| Factor return, total return, specific return | the session it was earned over | decimal: 0.01 is 1%. Total returns, dividends included, not less the risk-free rate |
| Specific risk | the close it was forecast at | daily volatility, decimal. Multiply by √252 for a year |
| Factor covariance | the close it was forecast at | daily variance. Multiply by 252 |
| Index level | the close | 100 on the model's first session |

**A high exposure means more of the thing named.** A high value exposure is a cheap
stock, a high leverage exposure an indebted one, and a high investment exposure a company
that is growing its assets and issuing shares. Size is large companies, the opposite sign
to the academic SMB. Short-term reversal is minus the last month's return.

A missing value is null, never zero. `<style>__imputed` marks an exposure filled from the
stock's size and industry because its own inputs were missing; leave those out when you
test the style itself.

## Name the model version

A change that alters any number is a new version, and versions never overwrite each other.
A read uses the model's production version unless `--model NAME@VERSION` names another.
**No version is in production yet** (2026-12-27), so a read without `--model` is refused.
The version to read is `us_equity_v1@4`, loaded for every session from 1999-01-04.
`duk factor models` shows each version's status.

**Do not rely on version 4 before mid-2013 yet.** Symantec's stored price and market cap
are 54.5 times too large until April 2011, and wrong by less until April 2013
([#515](https://github.com/rtrimble13/fafnir/issues/515)). The model weights by market cap, so this distorts the factor returns, most clearly
the software industry and liquidity. The prices are to be repaired and the history computed
again. `run_id`, on every row, says which run a number came from.

## From the command line

CI runs every command and every Python block on this page against fu's fixture
(`test/duk/test_factor_guide.py`), with the fixture's tickers and version in place of
these.

```bash
duk factor models --table
duk factor exposures AAPL MSFT --date 2020-06-15 --model us_equity_v1@4 --json
duk factor exposures --date 2020-06-15 --model us_equity_v1@4 -o exposures.csv
duk factor exposures AAPL --date 2020-06-15 --raw
duk factor returns --factor momentum,value -s 2020-06-01 -e 2020-06-15 --cumulative --model us_equity_v1@4
duk factor specific AAPL -s 2020-06-01 -e 2020-06-15 --model us_equity_v1@4
duk factor covariance --date 2020-06-15 --correlation --model us_equity_v1@4
duk factor indices --factor momentum -s 2020-06-01 -e 2020-06-15 --csv --model us_equity_v1@4
duk factor diagnostics --date 2020-06-15 --breached --model us_equity_v1@4
duk factor runs --model us_equity_v1@4
```

The second exposures command names no stock, so it writes the whole cross-section, and
`exposures.provenance.json` beside it. Every answer carries that block: the version, its
configuration hash, the runs read, and notes on anything a reader should know. The full
reference is [duk.md](duk.md#factor--the-factor-api).

## From Python: explain a stock's return

Each read is a function in `duk.datasource.factors` with the same name and arguments.
This takes two stocks over seven sessions and splits each return into its parts.

```python
import os

from duk.datasource import db, factors

DSN = os.environ["FAFNIR_DSN"]  # or an ApiAddress, over the HTTP API
MODEL = "us_equity_v1@4"
start, end = "2020-06-05", "2020-06-15"

ids = list(db.resolve_symbols(dsn=DSN, symbols=["AAPL", "MSFT"]).values())
span = {"dsn": DSN, "model": MODEL, "start_date": start, "end_date": end}
exposures = factors.factor_exposures(security_ids=ids, **span).table.to_pandas()
specific = factors.factor_specific(security_ids=ids, **span).table.to_pandas()
returns = factors.factor_returns(**span).table.to_pandas()

styles = list(returns.loc[returns["role"] == "style", "factor_code"].unique())
by_factor = returns.pivot(index="trade_date", columns="factor_code", values="factor_return")

# Each session's return is explained by the exposures of the close before it.
sessions = list(by_factor.index)
exposures["explains"] = exposures["date"].map(dict(zip(sessions, sessions[1:])))
rows = exposures.dropna(subset="explains").merge(
    specific[["security_id", "date", "total_return", "specific_return"]],
    left_on=["security_id", "explains"],
    right_on=["security_id", "date"],
    suffixes=("_known", ""),
)
day = by_factor.loc[rows["explains"]].reset_index(drop=True)
rows["market"] = day["market"]
rows["industry"] = [day.at[i, code] for i, code in enumerate(rows["industry_code"])]
rows["style"] = (rows[styles] * day[styles]).sum(axis=1)
rows["explained"] = rows["market"] + rows["industry"] + rows["style"]
rows["left_over"] = rows["total_return"] - rows["explained"] - rows["specific_return"]
print(rows[["security_id", "date", "total_return", "explained", "specific_return"]])
```

`left_over` is zero up to rounding, because the exposures are stored in single precision.
For a whole portfolio, with days linked into a period's return, use
`fu.analysis` or alpha-tango's `factor-performance-attribution` skill rather than
extending this.

## From Python: forecast a stock's risk

The risk of a stock is its factor risk, from its exposures and the covariance matrix, plus
its specific risk. This continues the example above, at the last close it read.

```python
import numpy as np

close = exposures[exposures["date"] == exposures["date"].max()].set_index("security_id")
matrix = factors.factor_covariance(dsn=DSN, model=MODEL, date=end).table.to_pandas()
matrix = matrix.set_index("factor")

x = close.reindex(columns=matrix.columns, fill_value=0.0)
x["market"] = 1.0
for security_id, code in close["industry_code"].items():
    x.loc[security_id, code] = 1.0
x = x.astype(float)

factor_variance = (x @ matrix * x).sum(axis=1)
own = specific[specific["date"] == close["date"].iloc[0]].set_index("security_id")
volatility = np.sqrt((factor_variance + own["specific_risk"] ** 2) * 252)
print(volatility)  # a year's volatility, as a decimal
```

It is a simple model: recent sessions count for more (half-lives of 126 sessions for the
factors and 84 for specific risk), and nothing else is adjusted. Use it to split and
compare risk. Expect it to understate the risk of a portfolio optimized against it.

## Over the API and MCP

- **HTTP API:** with `FAFNIR_API_URL` and `FAFNIR_API_KEY` set, the same commands and
  functions read over the API ([duk.md](duk.md#without-a-tunnel-the-http-api)). A
  stock-level read estimated at over 250,000 rows is refused; narrow the dates or name
  the stocks.
- **MCP:** the read profile has `factor_models`, `factor_exposures`, `factor_returns` and
  `factor_covariance` ([agent.md](agent.md)).

## Limitations of the inputs

State these with any result that rests on them.

| Limitation | What it does |
|---|---|
| History starts in 1999. Before 1998 the warehouse holds survivors only | No earlier exposures or returns exist |
| Delisting returns are imputed from the recorded reason, not observed (`return_imputed`) | Factor returns around failures are estimates; size, value and momentum are affected most |
| Market cap steps at filing dates, has no float adjustment, and sits on the primary share class | Size, liquidity and the regression's weights are slightly coarse |
| Restatements before 2026 are dated the day fafnir loaded them | Older fundamentals read as first reported |
| Industries are the SEC's SIC codes, merged into 26 groups; a change is dated at the first filing that shows it | Coarser and slower than a commercial classification. `industry_carried_back` marks a code applied before the first filing that shows it |
| Exchange, security type and currency are held only as of today before 2026 | A mild look-ahead in who is in the ESTU |
| Growth needs at least three fiscal years of statements | Mostly imputed in the first years. The date each factor is first fully observed is not measured yet, so `duk factor models` shows none |
| No covariance until 252 complete sessions exist | No risk forecast in 1999 |
| Prices are corrected in place | A past run reproduces exactly only while the prices it read are unchanged |

The full list is in fu's
[methodology, section 12](https://github.com/rtrimble13/fu/blob/main/docs/methodology.md#12-known-data-limitations)
and the
[master roadmap](plans/operation-fafnir-master-roadmap.md#known-limitations).

## Where to read more

| For | Read |
|---|---|
| Every command, option and note | [duk.md](duk.md#factor--the-factor-api) |
| Every table, view and file column | the [data dictionary](data_dictionary.md#schema-factor) |
| How each number is computed | fu's [methodology](https://github.com/rtrimble13/fu/blob/main/docs/methodology.md) |
| Attribution, risk and candidate factors in code | fu's [guides](https://github.com/rtrimble13/fu/blob/main/docs/guides/README.md) |
| How the pieces fit together | [architecture.md](architecture.md#the-factor-platform) |
| Loading, the nightly step, a new version | [operations.md](operations.md#the-factor-registry) |
| What has been validated, and what has not | [factors/validation.md](factors/validation.md) |
