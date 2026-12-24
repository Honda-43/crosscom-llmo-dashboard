"""回答が空の行と、URL を解決できなかった行の扱い(2026-12-24 事前登録)のテスト.

- 主分析：回答が空の行は欠測として扱う(分母から外す)
- 感度分析 a「空回答を引用なしとして数える（記録どおり）」・b「URL 解決の失敗を含む行を抜く」(長期判定だけ)
- 判定レポートの「観測の欠測」の欄に、空回答として欠測にした本数を出す
- 長期判定(12/28)より前の本物のデータでは、a・b も計算しない
作り物のデータだけを使う。
"""
import csv
import datetime as dt
import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "experiment_2x2"))

import summarize  # noqa: E402

JST = dt.timezone(dt.timedelta(hours=9))
HEAD = ["date", "experiment_id", "model", "target_url", "cited_article", "mentioned_v2", "error", "experiment_flag",
        "timestamp", "answer_text", "unresolved_redirects"]


def _row(day, slug, cited="0", answer="回答", unresolved="0", error="", eid="E01"):
    return {"date": day, "experiment_id": eid, "model": "gemini", "target_url": f"https://cross-com.jp/{slug}/",
            "cited_article": cited, "mentioned_v2": "0", "error": error, "experiment_flag": "pool",
            "timestamp": f"{day}T01:00:00Z", "answer_text": answer, "unresolved_redirects": unresolved}


def test_an_empty_answer_is_missing_in_the_main_analysis_only():
    pool = summarize.pool_slugs()
    s = sorted(pool)[0]
    empty, blank, ok = _row("2026-10-10", s, answer=""), _row("2026-10-10", s, answer="  \n "), _row("2026-10-10", s)
    assert summarize.empty_answer(empty) and summarize.empty_answer(blank) and not summarize.empty_answer(ok)
    assert not summarize.counted(empty, pool) and not summarize.counted(blank, pool) and summarize.counted(ok, pool)
    assert summarize.counted(empty, pool, empty_as_missing=False)                 # 感度分析 a
    # 回答の列の無い CSV(これまでのテストの作り物)は判定しない
    no_col = {k: v for k, v in empty.items() if k != "answer_text"}
    assert summarize.counted(no_col, pool)


def test_rows_with_an_unresolved_redirect_are_dropped_only_in_variant_b():
    pool = summarize.pool_slugs()
    r = _row("2026-10-10", sorted(pool)[0], unresolved="2")
    assert summarize.has_unresolved(r) and summarize.counted(r, pool)
    assert not summarize.counted(r, pool, drop_unresolved=True)
    assert not summarize.has_unresolved(_row("2026-10-10", sorted(pool)[0], unresolved=""))


def test_period_counts_the_three_ways():
    groups = summarize.load_allocation()
    pool = summarize.pool_slugs()
    a, b = sorted(pool)[:2]
    rows = [_row("2026-10-10", a, cited="0", answer=""),          # 空回答(記録は引用なし)
            _row("2026-10-11", b, cited="1", unresolved="1")]      # URL 解決の失敗あり
    span = ("2026-10-06", "2026-12-28")
    main = summarize.period(rows, span, "gemini", groups, pool)
    assert a not in main and main[b][1] == 1
    va = summarize.period(rows, span, "gemini", groups, pool, empty_as_missing=False)
    assert va[a][1] == 0 and va[b][1] == 1
    vb = summarize.period(rows, span, "gemini", groups, pool, drop_unresolved=True)
    assert a not in vb and b not in vb


def test_the_two_rows_are_only_for_the_long_term_judgement():
    groups, pool = summarize.load_allocation(), summarize.pool_slugs()
    assert summarize.record_variants([], ("2026-09-15", "2026-09-28"), ("2026-10-06", "2026-11-01"),
                                     "gemini", groups, pool) == []
    got = summarize.record_variants([], ("2026-09-15", "2026-09-28"), ("2026-10-06", "2026-12-28"),
                                    "gemini", groups, pool)
    assert [x[0] for x in got] == [summarize.SENS_EMPTY_AS_UNCITED, summarize.SENS_DROP_UNRESOLVED]


def _csv(tmp_path):
    slugs = sorted(summarize.load_allocation())
    rows = []
    for i, s in enumerate(slugs):
        rows.append(_row("2026-09-20", s, cited=str(i % 2), unresolved="1" if i % 7 == 0 else "0", eid=f"E{i:02d}"))
        rows.append(_row("2026-11-10", s, cited=str((i // 2) % 2), answer="" if i % 5 == 0 else "回答", eid=f"E{i:02d}"))
    path = tmp_path / "e.csv"
    with io.open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=HEAD)
        w.writeheader()
        w.writerows(rows)
    return path


def test_the_long_term_report_has_both_rows_and_the_empty_count(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(summarize.rerandomize, "load", lambda path=None: [])
    path = _csv(tmp_path)
    summarize.main(["--before", "2026-09-15:2026-09-28", "--after", "2026-10-06:2026-12-28", "--model", "gemini",
                    "--csv", str(path)])
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert any(x.startswith(summarize.SENS_EMPTY_AS_UNCITED) for x in lines)       # 感度分析の表の行
    assert any(x.startswith(summarize.SENS_DROP_UNRESOLVED) for x in lines)
    gaps = out[out.find(f"### {summarize.GAP_HEADING}"):]
    plan = set(summarize._default_plan("2026-11-10"))      # 欠測の欄は日ごとの計画の ID だけを数える
    n_empty = sum(1 for i in range(len(summarize.load_allocation())) if i % 5 == 0 and f"E{i:02d}" in plan)
    assert n_empty > 0
    assert f"うち、回答が空のため欠測にした行 {n_empty}本" in gaps
    assert f"{summarize.GAP_EMPTY_ANSWER} {n_empty}本" in gaps


def test_the_short_term_rerun_has_no_new_rows(tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(summarize.rerandomize, "load", lambda path=None: [])
    path = _csv(tmp_path)
    summarize.main(["--before", "2026-09-15:2026-09-28", "--after", "2026-10-06:2026-11-01", "--model", "gemini",
                    "--csv", str(path)])
    out = capsys.readouterr().out
    table = [x for x in out.splitlines() if x.startswith((summarize.SENS_EMPTY_AS_UNCITED, summarize.SENS_DROP_UNRESOLVED))]
    assert "感度分析（gemini）" in out and table == []


def test_nothing_is_computed_before_the_long_term_judgement(tmp_path, capsys, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("長期判定より前に、感度分析 a・b の組ごとの数字を計算した")
    monkeypatch.setattr(summarize, "record_variants", boom)
    monkeypatch.setattr(summarize, "is_synthetic", lambda p: False)
    monkeypatch.setattr(summarize, "_now_jst", lambda: dt.datetime(2026, 12, 24, 12, 0, tzinfo=JST))
    path = _csv(tmp_path)
    assert summarize.main(["--before", "2026-09-15:2026-09-28", "--after", "2026-10-06:2026-12-28",
                           "--model", "gemini", "--csv", str(path)]) == 0
    assert summarize.LONG_BLIND_MESSAGE in capsys.readouterr().out
