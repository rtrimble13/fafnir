#!/usr/bin/env python3
"""Audit-cycle source fetcher (DE-05 on) for a statements audit worksheet.

For every CIK in the worksheet, fetches from SEC EDGAR (data.sec.gov):
  - companyfacts (every XBRL fact the company filed), cached gzipped per CIK;
  - submissions (the filing list, with older pages), cached gzipped per CIK.
Then writes one pack per item: the worksheet item exactly as given, the XBRL facts
whose period ends within 7 days of the item's fiscal date (instants and durations),
and the filings within 18 months after it (form, filed, accession, primary doc).

It reads nothing from the warehouse and nothing either engine said. The User-Agent is
a generic client name with a placeholder contact, as SEC asks; no personal data.

    python3 -I scripts/audit/fetch_st.py WORKSHEET OUT_DIR CACHE_DIR
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

UA = "research-client contact@example.org"
PAUSE = 0.35  # SEC allows 10/s; stay well under


def get_json(url: str):
    req = urllib.request.Request(
        url, headers={"User-Agent": UA, "Accept-Encoding": "gzip"}
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            return json.loads(raw)
    except urllib.error.HTTPError as e:
        return {"_error": e.code}
    except Exception as e:
        return {"_error": f"{type(e).__name__}: {e}"[:200]}
    finally:
        time.sleep(PAUSE)


def cached(cache: Path, name: str, url: str):
    path = cache / f"{name}.json.gz"
    if path.exists():
        return json.loads(gzip.decompress(path.read_bytes()))
    data = get_json(url)
    path.write_bytes(gzip.compress(json.dumps(data).encode()))
    return data


def submissions(cache: Path, cik10: str) -> list[dict]:
    sub = cached(
        cache, f"sub-{cik10}", f"https://data.sec.gov/submissions/CIK{cik10}.json"
    )
    if "_error" in sub:
        return []
    pages = [sub.get("filings", {}).get("recent", {})]
    for f in sub.get("filings", {}).get("files", []):
        pages.append(
            cached(
                cache,
                f"sub-{cik10}-{f['name']}",
                f"https://data.sec.gov/submissions/{f['name']}",
            )
        )
    out = []
    for p in pages:
        for i, form in enumerate(p.get("form", [])):
            out.append(
                {
                    "form": form,
                    "filed": p["filingDate"][i],
                    "report_date": (p.get("reportDate") or [""] * (i + 1))[i],
                    "accession": p["accessionNumber"][i],
                    "primary_doc": (p.get("primaryDocument") or [""] * (i + 1))[i],
                }
            )
    return out


def facts_near(cf: dict, day: dt.date, days: int = 7) -> list[dict]:
    out = []
    for taxonomy, tags in (cf.get("facts") or {}).items():
        for tag, body in tags.items():
            for unit, vals in (body.get("units") or {}).items():
                for v in vals:
                    try:
                        end = dt.date.fromisoformat(v["end"])
                    except Exception:
                        continue
                    if abs((end - day).days) <= days:
                        out.append(
                            {
                                "tag": f"{taxonomy}:{tag}",
                                "unit": unit,
                                "start": v.get("start"),
                                "end": v["end"],
                                "val": v.get("val"),
                                "form": v.get("form"),
                                "filed": v.get("filed"),
                                "accn": v.get("accn"),
                                "fy": v.get("fy"),
                                "fp": v.get("fp"),
                                "frame": v.get("frame"),
                            }
                        )
    return out


def main(worksheet: str, out_dir: str, cache_dir: str) -> None:
    out, cache = Path(out_dir), Path(cache_dir)
    out.mkdir(parents=True, exist_ok=True)
    cache.mkdir(parents=True, exist_ok=True)
    items = [json.loads(line) for line in open(worksheet)]
    by_cik: dict[str, list[dict]] = {}
    for it in items:
        by_cik.setdefault(it["data"].get("cik") or "", []).append(it)
    for n, (cik, group) in enumerate(sorted(by_cik.items()), 1):
        todo = [
            it for it in group if not (out / f"item-{it['item']:04d}.json").exists()
        ]
        if not todo:
            continue
        cik10 = cik.zfill(10) if cik else ""
        cf = (
            cached(
                cache,
                f"cf-{cik10}",
                f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json",
            )
            if cik10
            else {"_error": "no cik"}
        )
        subs = submissions(cache, cik10) if cik10 else []
        for it in todo:
            day = dt.date.fromisoformat(it["date"])
            pack = {
                "worksheet_item": it,
                "sec": {
                    "cik": cik10,
                    "entity": cf.get("entityName"),
                    "companyfacts_url": (
                        f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik10}.json"
                    ),
                    "submissions_url": f"https://data.sec.gov/submissions/CIK{cik10}.json",
                    "companyfacts_error": cf.get("_error"),
                    "facts_near_fiscal_date": (
                        facts_near(cf, day) if "_error" not in cf else []
                    ),
                    "filings_after": [
                        f
                        for f in subs
                        if day - dt.timedelta(days=30)
                        <= dt.date.fromisoformat(f["filed"])
                        <= day + dt.timedelta(days=550)
                    ],
                    "cache": {
                        "companyfacts": str(cache / f"cf-{cik10}.json.gz"),
                        "submissions": str(cache / f"sub-{cik10}.json.gz"),
                    },
                },
            }
            (out / f"item-{it['item']:04d}.json").write_text(json.dumps(pack, indent=1))
        print(
            f"{n}/{len(by_cik)} cik {cik10} items {[it['item'] for it in todo]}",
            flush=True,
        )


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], sys.argv[3])
