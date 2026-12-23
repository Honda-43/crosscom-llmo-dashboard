"""介入ログ(output/interventions.csv)のテスト(2026-09-25).

固定したいのは4つ:
1. 日付の読み方。空欄・継続("2026-09-25〜")を取り違えないこと
2. 日付が未確定の介入を、今日や 0 として縦線にしないこと
3. 折れ線(R2)に縦線と凡例が出ること。施策(action_log)の線とは別の線であること
4. 週次レポートにその週の介入が出て、プール46本に触れる週は注意書きが出ること
"""
import datetime as dt

import plotly.graph_objects as go
import pytest

import board
import experiment_weekly as ew
import interventions

CSV = """# 注記行は読み飛ばす
date,intervention_id,description,scope,executor,touches_pool46
2026-09-20,I-01,Wikidata に企業エントリを登録,外部(エンティティ),本田さん(手動),no
,I-05,meta 改修(日付・対象ともに要確認),サイト(メタ),要確認,要確認
2026-09-25〜,I-06,Claudeforce 記事に D-39 等を適用,サイト(記事),要確認,要確認
2026-09-29,I-07,2x2 の処置反映と鮮度更新の訂正,プール46本,seo-agent,yes
"""


@pytest.fixture
def log(tmp_path):
    path = tmp_path / "interventions.csv"
    path.write_text(CSV, encoding="utf-8")
    return interventions.load(path)


def test_dates_are_parsed_including_the_ongoing_form(log):
    by_id = {r["intervention_id"]: r for r in log}
    assert by_id["I-01"]["date"] == dt.date(2026, 9, 20) and not by_id["I-01"]["ongoing"]
    assert by_id["I-06"]["date"] == dt.date(2026, 9, 25) and by_id["I-06"]["ongoing"]
    assert by_id["I-07"]["date"] == dt.date(2026, 9, 29)
    assert by_id["I-05"]["date"] is None, "日付が空の行を日付にしない"


def test_undated_rows_are_kept_but_never_drawn(log):
    assert [r["intervention_id"] for r in interventions.undated(log)] == ["I-05"]
    assert "I-05" not in [r["intervention_id"] for r in interventions.dated(log)]
    assert all(r["date"] for r in interventions.dated(log))


def test_the_window_uses_the_start_date_of_an_ongoing_intervention(log):
    got = interventions.in_window(dt.date(2026, 9, 21), dt.date(2026, 9, 27), log)
    assert [r["intervention_id"] for r in got] == ["I-06"]


def test_the_label_marks_an_ongoing_intervention(log):
    by_id = {r["intervention_id"]: r for r in log}
    assert interventions.label(by_id["I-06"]) == "I-06〜"
    assert interventions.label(by_id["I-01"]) == "I-01"


def test_the_log_is_written_by_the_dashboard_side_only():
    """I-10 は seo-agent 側が足したもの。以後は dashboard 側だけが書く。"""
    text = (interventions.INTERVENTIONS_FILE).read_text(encoding="utf-8")
    head = [ln for ln in text.splitlines() if ln.startswith("#")]
    assert any("dashboard 側だけが書く" in ln for ln in head)
    assert any("I-10" in ln for ln in head)


def test_the_real_log_parses_and_keeps_the_agreed_columns():
    rows = interventions.load()
    assert rows, "output/interventions.csv が読めない"
    assert interventions.FIELDS == ["date", "intervention_id", "description", "scope",
                                    "executor", "touches_pool46"]
    for row in rows:
        assert set(interventions.FIELDS) <= set(row)
    ids = [r["intervention_id"] for r in rows]
    assert len(set(ids)) == len(ids), "intervention_id が重複している"
    pool = [r for r in rows if r["touches_pool46"] == "yes"]
    # ビフォー期間中の編集(9/11 の一括反映・9/11〜14 のリンク増・9/15〜16 の追記)と
    # 9/29 の処置反映がプール46本に触れる
    # 10/02〜10/03 のピラー編集(I-20〜I-23・I-26)は46本の外の記事へのリンクだが、ピラー経由で46本に効きうるので yes
    # 10/11 の MA 移設(I-33)は E23・E27 の被リンク減(indirect)。指示どおり yes で記録
    # 10/09 の著者表示・著者ボックスのオフ(I-31・I-32)は全ページ一律で46本にも出る(本文は不変)ので yes
    # 10/18 の誤情報修正(I-41・E33 の26段落、I-42・同じ記事の FAQ の答え2か所、I-43・残りの30か所)は凍結46本の本文の変更なので yes
    assert [r["intervention_id"] for r in pool] == ["I-11", "I-12", "I-09", "I-07", "I-14",
                                                    "I-20", "I-21", "I-22", "I-23", "I-26", "I-31", "I-32", "I-33",
                                                    "I-41", "I-42", "I-43",
                                                    # 10/22 の事実訂正(I-50・I-51 は E22、I-52 は E05。便VC)は凍結46本の本文の変更なので yes
                                                    "I-50", "I-51", "I-52",
                                                    # 12/23 のフッターの著作権表記(I-71)は全ページ一律で46本の表示にも出る(本文は不変)ので yes
                                                    "I-71"]
    by_id = {r["intervention_id"]: r for r in rows}
    # 9/29 に入れる訂正は1本(E37 は 9/22 に実験外で適用済み。
    # agentforce-vibes は 2026-09-26 に訂正見送り —— 戦略管制塔の裁定で凍結明けへ)
    assert "訂正1件" in by_id["I-07"]["description"]
    assert "agentforce-features" in by_id["I-07"]["description"]
    assert "agentforce-vibes" not in by_id["I-07"]["description"]
    e37 = by_id["I-08"]
    assert e37["date"] == dt.date(2026, 9, 22) and e37["touches_pool46"] == "no"
    assert "watch" in e37["scope"], "E37 は実験外(watch)"
    # I-05 は「2026-09-15より前」で1日に定まらない。縦線にはしない
    assert [r["intervention_id"] for r in interventions.undated(rows)] == ["I-05"]
    # 終わりのある範囲("2026-09-20〜22")は開始日で読み、継続(ongoing)にはしない。
    # 継続は末尾が印で終わるもの("2026-09-25〜")だけ
    assert by_id["I-04"]["date"] == dt.date(2026, 9, 20) and not by_id["I-04"]["ongoing"]
    assert by_id["I-09"]["date"] == dt.date(2026, 9, 15) and not by_id["I-09"]["ongoing"]
    assert by_id["I-06"]["ongoing"], "2026-09-25〜 は継続"


# --- 折れ線(R2)の縦線 ---------------------------------------------------------
def test_the_chart_gets_one_dotted_line_per_dated_intervention(log):
    figure = go.Figure()
    legend = board.intervention_annotations(figure, log)
    lines = [s for s in figure.layout.shapes if s.type == "line"]
    assert len(lines) == 3, "日付のある3件だけ線にする"
    assert {s.line.dash for s in lines} == {"dot"}, "施策の破線(dash)と区別する"
    assert "I-06〜" in legend and "I-01" in legend
    assert "プール46本に触れる" in legend, "混ざる介入は凡例で知らせる"
    assert "日付が1日に定まらない(縦線なし): I-05" in legend


def test_a_missing_log_does_not_break_the_chart(monkeypatch):
    monkeypatch.setattr(board.interventions, "load", lambda: [])
    figure = go.Figure()
    assert board.intervention_annotations(figure) == ""
    assert not figure.layout.shapes


# --- 週次レポート -------------------------------------------------------------
MON = dt.date(2026, 10, 5)          # 前の週 = 9/28〜10/4(9/29 の処置反映を含む)


def _weekly(log, tmp_path, report_date=MON):
    return ew.build(report_date, [], pool=[{"id": "E01", "layer": "古",
                                            "url": "https://cross-com.jp/a/"}],
                    raw_dir=tmp_path, experiment_dir=tmp_path, monthly_dir=tmp_path,
                    intervention_rows=log)


def test_the_weekly_report_lists_this_weeks_interventions(log, tmp_path):
    text = _weekly(log, tmp_path)
    section = text.split("## 4. この週の介入")[1].split("## 5.")[0]
    assert "I-07" in section and "2x2 の処置反映" in section
    assert "I-01" not in section, "前の週の介入は出さない"
    assert "プール46本に触れる介入がこの週にある" in section
    assert "日付が1日に定まらない" in section and "I-05" in section


def test_a_week_without_interventions_says_so(log, tmp_path):
    text = _weekly(log, tmp_path, dt.date(2026, 10, 19))      # 10/12〜10/18
    section = text.split("## 4. この週の介入")[1].split("## 5.")[0]
    assert "この週に実施した介入はない" in section
    assert "プール46本に触れる介入がこの週にある" not in section


def test_i07_notes_the_multi_paragraph_faq_conversion():
    """B-24：複数段落回答の6本は <br> でつないで変換した(2026-09-29)。判定の5通り目の理由。"""
    by_id = {r["intervention_id"]: r for r in interventions.load()}
    assert "B-24" in by_id["I-07"]["note"] and "<br>" in by_id["I-07"]["note"]



def test_i14_records_b33_as_a_site_wide_change_on_0930():
    """B-33 外部リンク別タブ化(2026-09-30)。全記事に一様・本文不変。判定では全組共通の変化として扱う。"""
    row = {r["intervention_id"]: r for r in interventions.load()}["I-14"]
    assert row["raw_date"] == "2026-09-30" and row["scope"] == "サイト全体"
    assert row["executor"] == "管制室" and row["touches_pool46"] == "yes"
    assert 'target="_blank" rel="noopener noreferrer"' in row["description"]
    assert "全組共通" in row["note"] and "1,207本" in row["note"]


def test_i15_to_i17_record_the_form_changes_as_outside_the_experiment():
    """B-32 の表示ラベル変更(I-15・I-16)と 1337 の旧事業フォーム撤去(I-17)。L4 の計測のみで判定には使わない。"""
    rows = {r["intervention_id"]: r for r in interventions.load()}
    assert [rows[i]["raw_date"] for i in ("I-15", "I-16", "I-17")] == ["2026-09-26", "2026-09-30", "2026-09-30"]
    for i in ("I-15", "I-16", "I-17"):
        assert rows[i]["touches_pool46"] == "no"
        assert rows[i]["note"] == "L4（問い合わせ）の計測に関わる変更。実験の判定には使わない"
    assert all(pid in rows["I-15"]["scope"] for pid in ("68", "1891", "5702", "5801"))
    assert all(pid in rows["I-16"]["scope"] for pid in ("2231", "6443", "5706"))
    assert "1337" in rows["I-17"]["scope"] and rows["I-17"]["executor"] == "制作管制"


def test_i44_to_i46_record_the_d44_fixes_outside_the_frozen_46_and_match_the_handoff_copies():
    """D-44(10/18)：凍結外37本(I-44)・ピラーA の断り(I-45)・凍結外15本(I-46)。53行は入れず、記事ごとの行は output/handoff/ の写しを参照する。"""
    import csv
    import os
    import re

    rows = {r["intervention_id"]: r for r in interventions.load()}
    assert [rows[i]["scope"] for i in ("I-44", "I-45", "I-46")] == ["site_content", "ピラーA", "site_content"]
    assert all(rows[i]["touches_pool46"] == "no" and rows[i]["raw_date"] == "2026-10-18" for i in ("I-44", "I-45", "I-46"))
    assert "アフター期間は分けない" in rows["I-45"]["note"]

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    handoff = os.path.join(root, "output", "handoff")
    pool = open(os.path.join(root, "config", "prompts_experiment.csv"), encoding="utf-8-sig").read()

    def slugs(name):
        with open(os.path.join(handoff, name), encoding="utf-8-sig") as f:
            return [re.match(r"/?([a-z0-9-]+)", r["scope"]).group(1) for r in csv.DictReader(f)]

    ug, uj = slugs("interventions_handoff_bunUG_20261018.csv"), slugs("interventions_handoff_bunUJ_20261018.csv")
    assert len(ug) == 38 and "agentforce-guide" in ug and len(uj) == 15
    assert "37本" in rows["I-44"]["description"] and "15本" in rows["I-46"]["description"]
    assert not [s for s in ug + uj if f"/{s}/" in pool], "凍結46本は0本"
    assert "interventions_handoff_bunUG_20261018.csv" in rows["I-44"]["note"]
    assert "interventions_handoff_bunUJ_20261018.csv" in rows["I-46"]["note"]


def test_i44_note_keeps_the_original_text_and_appends_which_time_is_the_record():
    """I-44：記録の時刻は第2版(最後のリビジョン)。元の note は残し、末尾に追記する。"""
    note = {r["intervention_id"]: r for r in interventions.load()}["I-44"]["note"]
    head, sep, tail = note.partition("【2026-10-18 追記】")
    assert sep and head.startswith("凍結46本は0本。") and "（ピラーA の1行を除く37行）" in head
    assert "第2版（最後のリビジョン）" in tail and "17:13〜17:18 に重なって" in tail


def test_rows_of_oct_18_written_by_9c_or_9d_note_the_single_session_but_earlier_rows_do_not():
    """10/18 の 9c／9d は表示名で、書き込みは e0eede5c の1セッション。10/18 より前の 9d は別のセッションなので訂正しない。"""
    mark = "【2026-10-18 訂正】executor の 9c／9d は Claude Code の表示名。実際の書き込みはすべて seo-agent（e0eede5c）の1セッション（制作管制の確認）"
    rows = interventions.load()
    named = [r for r in rows if "9c" in r["executor"] or "9d" in r["executor"]]
    fixed = [r["intervention_id"] for r in named if r["raw_date"] == "2026-10-18"]
    assert fixed == ["I-38", "I-39", "I-40", "I-41", "I-42", "I-43", "I-44", "I-46"]
    for r in named:
        assert (r["note"].endswith(mark)) == (r["raw_date"] == "2026-10-18"), r["intervention_id"]


def test_i45_note_appends_the_writing_session_without_the_disputed_count():
    """I-45：書き込みは e0eede5c。107件には本田さんの下書き・自動保存が含まれるため、件数は note に入れない。"""
    r = {r["intervention_id"]: r for r in interventions.load()}["I-45"]
    assert r["executor"] == "記事制作" and r["note"].startswith("リビジョン 9083（前は 8438・2026-10-02）。")
    tail = r["note"].split("【2026-10-18 追記】")[-1]
    assert "seo-agent（e0eede5c）" in tail and "17:13:54〜17:25:30" in tail and "107件" not in tail
