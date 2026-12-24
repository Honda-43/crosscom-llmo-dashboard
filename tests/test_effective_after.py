"""12/02 からの観測なしを踏まえた長期判定の準備(2026-12-24・効果測定チャットの判断).

- 長期判定のレポートの冒頭に「実質のアフター期間」の注記(観測のあった日・回数は行から数える)
- 週ごとの推移の表示は、観測のある週までで止まる
- 第3観測層の月次報告は、答えの取れた観測が0本の月は「観測なし（利用枠の問題）」と出す
作り物のデータだけを使う(本物の組ごとの数字は 12/28 まで出さない)。
"""
import csv
import datetime as dt
import io
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "experiment_2x2"))
sys.path.insert(0, str(ROOT / "src"))

import summarize  # noqa: E402
import marketing_by_what as mbw  # noqa: E402

Q429 = "429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': 'You exceeded your current quota'}}"
LONG = ("2026-10-06", "2026-12-28")


def _days(start, end):
    d, last = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    while d <= last:
        yield d.isoformat()
        d += dt.timedelta(days=1)


def _rows(slugs):
    """10/06〜12/01 は毎日2本ずつ観測、12/03〜12/24 は毎日 429。"""
    rows = []
    for i, day in enumerate(_days("2026-10-06", "2026-12-01")):
        for k in range(2):
            s = slugs[(2 * i + k) % len(slugs)]
            rows.append({"date": day, "experiment_id": f"E{k}", "model": "gemini", "target_url": f"https://cross-com.jp/{s}/",
                         "cited_article": str(k), "error": "", "experiment_flag": "pool"})
    for day in _days("2026-12-03", "2026-12-24"):
        rows.append({"date": day, "experiment_id": "E1", "model": "gemini", "target_url": f"https://cross-com.jp/{slugs[0]}/",
                     "cited_article": "", "error": Q429, "experiment_flag": "pool"})
    return rows


def test_the_note_counts_the_days_and_observations_that_were_taken():
    slugs = sorted(summarize.load_allocation())
    rows = _rows(slugs) + [dict(_rows(slugs)[0], model="claude")]
    assert summarize.effective_after(rows, LONG)[:2] == (57, 114)
    assert summarize.effective_after_note(rows, LONG) == (
        "実質のアフター期間は 2026-10-06〜12-01（観測のあった日 57日・114回）。"
        "12/02〜12/28 は Gemini の利用枠の問題（12/03 以降、すべての呼び出しが 429）で観測なし。"
        "欠測は4組に同じようにかかるため判定の偏りにはならないが、予定の12週分に対して約8週分のため比べる力は下がる")


def test_the_short_term_judgement_has_no_note():
    assert summarize.effective_after_note([], ("2026-10-06", "2026-11-01")) is None


def test_the_note_is_at_the_top_of_the_long_term_report(tmp_path, capsys, monkeypatch):
    slugs = sorted(summarize.load_allocation())
    path = tmp_path / "e.csv"
    rows = _rows(slugs)
    with io.open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]) + ["mentioned_v2", "timestamp"])
        w.writeheader()
        w.writerows(dict(r, mentioned_v2="0", timestamp=f"{r['date']}T01:00:00Z") for r in rows)
    monkeypatch.setattr(summarize.rerandomize, "load", lambda path=None: [])
    summarize.main(["--before", "2026-09-15:2026-09-28", "--after", "2026-10-06:2026-12-28", "--model", "gemini",
                    "--csv", str(path)])
    out = capsys.readouterr().out
    at = out.find(f"### {summarize.EFFECTIVE_AFTER_HEADING}")
    assert 0 <= at < out.find(f"## {summarize.CONFOUNDER_HEADING}")
    assert "実質のアフター期間は 2026-10-06〜12-01（観測のあった日 57日・114回）" in out


def test_the_weekly_display_stops_at_the_last_week_with_observations():
    groups = summarize.load_allocation()
    weeks = summarize.weekly_cells(_rows(sorted(groups)), LONG, "gemini", groups, summarize.pool_slugs())
    assert weeks[0][0] == "2026-10-06"
    # 12/01 の週(12/01〜12/07)が最後。12/08 以降の週(観測なし)は行を作らない
    assert weeks[-1][0] == "2026-12-01" and len(weeks) == 9


def test_a_month_without_answers_is_reported_as_no_observation(tmp_path):
    for day in ("2026-12-03", "2026-12-04"):
        d = tmp_path / day
        d.mkdir()
        for n in range(6):
            (d / f"PM-{n}_gemini.json").write_text(json.dumps({"date": day, "prompt_id": f"PM-{n}", "error": Q429}),
                                                   encoding="utf-8")
    text = mbw.report("2026-12", root=tmp_path)
    assert "**観測なし（利用枠の問題）**" in text
    assert "Gemini の行 12本・答えの取れた観測 0本（429（利用枠切れ） 12本）" in text
    assert "## (1)" not in text and "### ChatGPT（B-2・手作業）" in text


def test_a_month_without_rows_says_so(tmp_path):
    assert mbw.no_observation_status([]) == mbw.NO_OBS_NONE
    assert "観測なし（その月の行が無い）" in mbw.report("2027-02", root=tmp_path)


def test_the_last_week_gets_a_one_line_note_and_the_table_is_unchanged(capsys):
    groups = summarize.load_allocation()
    pool = summarize.pool_slugs()
    rows = _rows(sorted(groups))
    summarize.print_weekly(rows, LONG, groups, pool)
    out = capsys.readouterr().out
    note = "※ 最後の週（12/01〜12/07）は 12/01 の1日分のみの観測"
    assert out.count(note) == 2                             # 表示1・表示2 の表のそれぞれの直後
    lines = out.splitlines()
    for at in [i for i, x in enumerate(lines) if x == note]:
        assert lines[at - 1] == "" and lines[at - 2].startswith("| 12/01〜12/07 |")
    # 表の行・ラベルは注記の有無で変わらない
    without = "\n".join(x for x in lines if x != note)
    summarize.print_weekly(rows, ("2026-10-06", "2026-11-30"), groups, pool)
    assert "最後の週" not in capsys.readouterr().out       # 最後の週が7日とも観測のある期間では出ない
    assert summarize.weekly_cells(rows, LONG, "gemini", groups, pool)[-1][:2] == ("2026-12-01", "2026-12-07")
    assert "| 12/01〜12/07 |" in without
