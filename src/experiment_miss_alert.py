# -*- coding: utf-8 -*-
"""experiment_miss_alert.py — 実験の観測の欠測の見張り(2026-12-24 新設).

なぜ要るか
  実験の観測(experiment.yml)は、429 だけの欠測では警告に留めて成功(exit 0)で終わる。2026-12-03 から
  Gemini の 429 で毎日14本すべてが欠測していたが、ジョブは「成功」と表示され、12/24 まで気づかなかった。
  実験のファイル(observation_lock の対象)は長期判定まで変えないため、見張りは別のジョブとして持つ。

やること
  その日(JST)の llm_experiment の行を読み、観測計画(settings.experiment_plan)の Gemini の本数に対して
  答えの取れなかった本数を数える。欠測が計画の半分以上なら Slack に
  「実験の観測で欠測：計画〇本・欠測〇本・理由〇」と送り、終了コード 1 でワークフローを失敗にする。

  読むのは行の数と date・experiment_id・model・error の列だけ。組ごとの数字・cited_article の値は読まない
  (読み込んだ直後にこの4列だけを残す)。

usage:
  python src/experiment_miss_alert.py                    # 今日(JST)。毎日 11:00 JST(experiment_miss_alert.yml)
  python src/experiment_miss_alert.py --date 2026-12-24
  python src/experiment_miss_alert.py --csv rows.csv     # シートの代わりに CSV を読む(テスト・手元確認)
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import io
import json
import os
import re
import sys
import urllib.request
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

JST = dt.timezone(dt.timedelta(hours=9), name="JST")
KEEP = ("date", "experiment_id", "model", "error")
NO_ROW = "行なし（その日の行が無い。ジョブが動かなかった可能性）"
THRESHOLD = 0.5   # 計画の半分以上が欠測なら知らせる


def only_needed(rows: Iterable[Dict[str, str]]) -> List[Dict[str, str]]:
    """行の数と error を見るのに要る4列だけを残す(cited_article などは捨てる)。"""
    return [{k: str(r.get(k, "") or "") for k in KEEP} for r in rows]


def reason_of(error: str) -> str:
    """欠測の理由の短い名前。429 は quotaId から 1日あたり／1分あたり を分ける(本文に無ければ種類不明)。"""
    e = error or ""
    if "429" in e or "RESOURCE_EXHAUSTED" in e:
        if "PerDay" in e:
            kind = "1日あたりの上限"
        elif "PerMinute" in e:
            kind = "1分あたりの上限"
        else:
            kind = "種類不明・quotaId なし"
        return f"429（{kind}）"
    if "503" in e or "UNAVAILABLE" in e:
        return "503"
    if e.startswith(("skipped", "job_timeout")):
        return e.split(":", 1)[0]
    return "その他：" + re.sub(r"\s+", " ", e)[:60]


def check(day: str, planned: Sequence[str], rows: Iterable[Dict[str, str]]) -> Tuple[int, int, Dict[str, int]]:
    """(計画の本数, 欠測の本数, {理由: 本数})。Gemini の行だけを見る。"""
    ok, errors = set(), {}
    for r in only_needed(rows):
        if r["date"][:10] != day or not r["model"].lower().startswith("gemini"):
            continue
        eid = r["experiment_id"].strip()
        if r["error"].strip():
            errors[eid] = r["error"].strip()
        else:
            ok.add(eid)
    missing = [e for e in planned if e not in ok]
    reasons = collections.Counter(reason_of(errors[e]) if e in errors else NO_ROW for e in missing)
    return len(planned), len(missing), dict(reasons)


def message(planned: int, missing: int, reasons: Dict[str, int], day: str) -> str:
    why = "・".join(f"{k} {v}本" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1]))
    return f"実験の観測で欠測：計画{planned}本・欠測{missing}本・理由{why}（{day}）"


def should_alert(planned: int, missing: int) -> bool:
    return planned > 0 and missing >= planned * THRESHOLD


def post_slack(text: str, webhook: Optional[str] = None) -> bool:
    url = (webhook if webhook is not None else os.getenv("SLACK_WEBHOOK_URL", "")).strip()
    if not url:
        print(f"[slack] SLACK_WEBHOOK_URL が無いため送らない：{text}")
        return False
    req = urllib.request.Request(url, data=json.dumps({"text": text}).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15):
        pass
    return True


def planned_ids(day: str) -> List[str]:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import settings
    return [p["id"] for p in settings.experiment_plan(day).get("gemini") or []]


def read_sheet() -> List[Dict[str, str]]:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import sheets_writer
    from settings import TAB_EXPERIMENT
    return only_needed(sheets_writer._read_tab(TAB_EXPERIMENT))


def read_csv(path: str) -> List[Dict[str, str]]:
    with io.open(path, encoding="utf-8") as fh:
        return only_needed(csv.DictReader(fh))


def run(day: str, planned: Sequence[str], rows: Iterable[Dict[str, str]],
        send: Callable[[str], bool] = post_slack) -> int:
    n, missing, reasons = check(day, planned, rows)
    if not n:
        print(f"[info] {day} は実験の観測の計画が無い")
        return 0
    text = message(n, missing, reasons, day)
    if not should_alert(n, missing):
        print(f"[ok] {text}" if missing else f"[ok] {day}：計画{n}本・欠測0本")
        return 0
    print(f"[alert] {text}")
    try:
        send(text)
    except Exception as e:  # noqa: BLE001  Slack に届かなくてもワークフローは失敗にする
        print(f"[slack] 送れなかった：{e!r}")
    return 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--date", help="観測日 YYYY-MM-DD（省略時は今日 JST）")
    ap.add_argument("--csv", help="シートの代わりに読む CSV（date・experiment_id・model・error の列）")
    a = ap.parse_args(argv)
    day = a.date or dt.datetime.now(JST).date().isoformat()
    rows = read_csv(a.csv) if a.csv else read_sheet()
    return run(day, planned_ids(day), rows)


if __name__ == "__main__":
    sys.exit(main())
