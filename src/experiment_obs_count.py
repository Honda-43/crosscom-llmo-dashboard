# -*- coding: utf-8 -*-
"""experiment_obs_count.py — 実験の観測の本数を日ごとに数えて記録する(2026-12-24 新設・制作管制 管GJ 続き).

なぜ要るか
  experiment.yml は 429 だけの欠測でも「成功」で終わる。12/02〜12/24 の23日間、取得0本が続いたのに気づけなかった。
  ワークフローの「成功」ではなく、シートに実際に入った答えの数を毎日数えて残す。
  observation_lock の外に置く。観測の道具(experiment.yml・run_experiment.py・settings.py ほか)は読むだけで変えない。

数え方(2026-12-24 の手作業の集計と同じ)
  シート llm_experiment の model が gemini の行から、date・experiment_id・model・error の4列だけを使う
  (experiment_miss_alert.only_needed。組ごとの数字・cited_article は読まない)。
  取得した本数 = その日に error が空の experiment_id の数(重複は1本)。
  欠けた本の理由 = error のある experiment_id のうち、その日に取れなかったものを reason_of で分ける。
  計画(名目)= settings.experiment_daily_count(今のコードで計算した値。当時の実際の割当と違う日があり得る)。

記録
  data/experiment_obs_count.csv を、実験の巡回の始まり(2026-09-15)から今日(JST)まで毎回すべて数え直して書き直す。
  列：date, got, planned, rows, zero, decreased, reasons
    zero      … 計画が1本以上あるのに取得0本なら 1
    decreased … 前日より取得が減ったら 1(前日が無い最初の日は 0)
  今日が zero なら Slack に「【本田さんへ】…」を送る(SLACK_WEBHOOK_URL。無ければ表示だけ)。終了コードは常に 0
  (記録の commit を止めないため。欠測でワークフローを失敗にするのは experiment_miss_alert の役目)。

usage:
  python src/experiment_obs_count.py                       # 今日(JST)まで。毎日 11:10 JST(experiment_obs_count.yml)
  python src/experiment_obs_count.py --date 2026-12-24
  python src/experiment_obs_count.py --csv rows.csv --out x.csv --no-plan   # テスト・手元確認
"""
from __future__ import annotations

import argparse
import collections
import csv
import datetime as dt
import io
import os
import sys
from typing import Callable, Dict, Iterable, List, Optional, Sequence

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import experiment_miss_alert as ema  # noqa: E402

JST = ema.JST
START = "2026-09-15"
COLUMNS = ("date", "got", "planned", "rows", "zero", "decreased", "reasons")
DEFAULT_OUT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "data", "experiment_obs_count.csv")


def count_day(day: str, rows: Iterable[Dict[str, str]]) -> Dict[str, object]:
    """その日の Gemini の行から (取得本数, 行数, {理由: 本数})。"""
    g = [r for r in rows if r["date"][:10] == day and r["model"].lower().startswith("gemini")]
    ok = {r["experiment_id"].strip() for r in g if not r["error"].strip()}
    err: Dict[str, str] = {}
    for r in g:
        eid = r["experiment_id"].strip()
        if r["error"].strip() and eid not in ok:
            err[eid] = ema.reason_of(r["error"].strip())
    return {"got": len(ok), "rows": len(g), "reasons": dict(collections.Counter(err.values()))}


def days(start: str, end: str) -> List[str]:
    a, b = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    return [(a + dt.timedelta(days=i)).isoformat() for i in range((b - a).days + 1)]


def build(end: str, rows: Sequence[Dict[str, str]], plan_of: Callable[[str], int]) -> List[Dict[str, object]]:
    out: List[Dict[str, object]] = []
    prev: Optional[int] = None
    for day in days(START, end):
        c = count_day(day, rows)
        planned = plan_of(day)
        if not c["rows"] and not c["got"]:
            reasons = "行なし（ジョブが動かなかった可能性）" if planned else ""
        else:
            reasons = "・".join(f"{k} {v}本" for k, v in sorted(c["reasons"].items(), key=lambda kv: -kv[1]))
        out.append({
            "date": day, "got": c["got"], "planned": planned, "rows": c["rows"],
            "zero": int(planned > 0 and c["got"] == 0),
            "decreased": int(prev is not None and c["got"] < prev),
            "reasons": reasons,
        })
        prev = int(c["got"])
    return out


def zero_streak(table: Sequence[Dict[str, object]]) -> int:
    n = 0
    for r in reversed(table):
        if r["zero"]:
            n += 1
        else:
            break
    return n


def write_csv(path: str, table: Sequence[Dict[str, object]]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with io.open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS, lineterminator="\n")
        w.writeheader()
        w.writerows(table)


def alert_text(table: Sequence[Dict[str, object]]) -> Optional[str]:
    t = table[-1]
    if not t["zero"]:
        return None
    return (f"【本田さんへ】実験の観測が0本でした（{t['date']}・計画{t['planned']}本）。"
            f"理由：{t['reasons'] or '不明'}。0本は{zero_streak(table)}日続いています。"
            "記録：data/experiment_obs_count.csv")


def run(end: str, rows: Sequence[Dict[str, str]], plan_of: Callable[[str], int], out: str,
        send: Callable[[str], bool] = ema.post_slack) -> int:
    table = build(end, rows, plan_of)
    write_csv(out, table)
    t = table[-1]
    flags = [s for s, on in (("0本", t["zero"]), ("前日より減少", t["decreased"])) if on]
    print(f"[count] {t['date']}：取得{t['got']}本・計画{t['planned']}本" + (f"（{'・'.join(flags)}）" if flags else ""))
    text = alert_text(table)
    if text:
        print(f"[alert] {text}")
        try:
            send(text)
        except Exception as e:  # noqa: BLE001  Slack に届かなくても記録は残す
            print(f"[slack] 送れなかった：{e!r}")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--date", help="ここまで数える YYYY-MM-DD（省略時は今日 JST）")
    ap.add_argument("--csv", help="シートの代わりに読む CSV（date・experiment_id・model・error の列）")
    ap.add_argument("--out", default=DEFAULT_OUT)
    ap.add_argument("--no-plan", action="store_true", help="計画を 14 本として扱う（settings を読まないテスト用）")
    a = ap.parse_args(argv)
    end = a.date or dt.datetime.now(JST).date().isoformat()
    rows = ema.read_csv(a.csv) if a.csv else ema.read_sheet()
    if a.no_plan:
        plan_of = lambda d: 14  # noqa: E731
    else:
        import settings
        plan_of = settings.experiment_daily_count
    return run(end, rows, plan_of, a.out)


if __name__ == "__main__":
    sys.exit(main())
