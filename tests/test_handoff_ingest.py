"""seo-agent の渡し用の行の自動取り込み(src/handoff_ingest.py)のテスト(2026-12-23・本田さん決定).

作り物のファイルだけを使う(本物の outbox・interventions.csv・日誌・git・Slack には触れない)。
- 自動で記録される場合(URL の scope の移し替え・新記事の「要確認」・写しのバイト一致・日誌・処理済み)
- 止まる場合5種類(touches_pool46・リンクの本数の違い・正本と合わない sessionId・列や日付が読めない・reports/ の報告)
- 二度読まない
- 記録した後の pytest が通らなければ元に戻る
"""
import csv
import datetime as dt
import io
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import handoff_ingest as hi  # noqa: E402

CANON = "0a593b24"
NOW = dt.datetime(2026, 12, 24, 10, 0, tzinfo=hi.JST)
HEADER = ",".join(hi.COLUMNS)
INTERVENTIONS = ("# 介入ログ(作り物)\n"
                 "date,intervention_id,description,scope,executor,touches_pool46,note\n"
                 "2026-12-23,I-86,既存の行,page 5706,seo-agent（0a593b24）,no,16:53\n"
                 "2026-12-23,I-87,既存の行2,設定,本田（管理画面）,no,\n")
DIARY = "# 日誌(作り物)\n\n## 2026-12-23／既存の項\n- 既存の行\n"


class Calls:
    def __init__(self, passed=True):
        self.passed, self.tests, self.commits, self.slack = passed, 0, [], 0

    def run_tests(self, repo):
        self.tests += 1
        return self.passed, "1 passed" if self.passed else "FAILED tests/test_x.py::test_y\n1 failed"

    def commit(self, repo, paths, message):
        self.commits.append((list(paths), message))
        return True, ""

    def notify(self, settings, log=print, **k):
        self.slack += 1
        return True


@pytest.fixture
def env(tmp_path):
    repo = tmp_path / "dash"
    (repo / "output" / "reports").mkdir(parents=True)
    outbox = tmp_path / "seo" / "output" / "handoff_outbox"
    outbox.mkdir(parents=True)
    s = hi.Settings(outbox=outbox, claude_md=tmp_path / "seo" / "CLAUDE.md", handoff_dir=repo / "output" / "handoff",
                    interventions=repo / "output" / "interventions.csv",
                    diary=repo / "output" / "reports" / "diary.md", repo=repo)
    s.interventions.write_text(INTERVENTIONS, encoding="utf-8")
    s.diary.write_text(DIARY, encoding="utf-8")
    return s


def put(s, rows, name=f"handoff_20261224_093000_{CANON}.csv", header=HEADER):
    path = s.outbox / name
    path.write_bytes((header + "\n" + "\n".join(rows) + "\n").encode("utf-8"))
    return path


def go(s, calls, **k):
    return hi.run(s, now=NOW, canonical=lambda p: CANON, tests=calls.run_tests, sync=None, commit=calls.commit,
                  slack=calls.notify, log=lambda m: None, **k)


def rows_of(path):
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(line for line in fh if not line.startswith("#")))


OK_ROWS = [
    "h-001,2026-12-24,CTA の説明文を修正,https://cross-com.jp/salesforce-partner/,seo-agent（0a593b24）,no,0,0,10:01",
    "h-002,2026-12-24,新記事を公開,new_article,seo-agent（0a593b24）,no,n/a,n/a,公開 10:05",
    "h-003,2026-12-24,サイトマップの設定,Google XML Sitemapsの設定,本田（管理画面）,no,n/a,n/a,",
]


# --- 自動で記録される場合 ------------------------------------------------------
def test_a_clean_file_is_recorded_the_same_way_as_by_hand(env):
    calls = Calls()
    src = put(env, OK_ROWS)
    raw = src.read_bytes()
    res = go(env, calls)
    assert res.recorded == [(src.name, ["I-88", "I-89", "I-90"])] and not res.held
    rows = rows_of(env.interventions)
    assert [r["intervention_id"] for r in rows] == ["I-86", "I-87", "I-88", "I-89", "I-90"]
    url, new, honda = rows[2:]
    assert url["scope"] == "site_content" and url["note"] == "対象：https://cross-com.jp/salesforce-partner/。10:01"
    assert url["touches_pool46"] == "no" and url["executor"] == "seo-agent（0a593b24）"
    assert new["scope"] == "new_article" and new["note"] == "公開 10:05。実験用プロンプトとの重なり：要確認"
    assert honda["scope"] == "Google XML Sitemapsの設定" and honda["executor"] == "本田（管理画面）"
    # 既存の行はそのまま(追記のみ)
    assert env.interventions.read_text(encoding="utf-8").startswith(INTERVENTIONS)
    # 元のファイルの写しはバイト単位で同じ。outbox の元は残す(処理済みは processed.csv で覚える)
    assert (env.handoff_dir / src.name).read_bytes() == raw and src.exists()
    assert [r["handoff_id"] for r in rows_of(env.processed)] == ["h-001", "h-002", "h-003"]
    diary = env.diary.read_text(encoding="utf-8")
    assert diary.startswith(DIARY)
    assert f"- {src.name} の h-001 → I-88：CTA の説明文を修正" in diary and "の h-003 → I-90：" in diary
    # 新記事は確認待ちとして HOLD_REPORT.md に載る(記録は進める)
    report = env.hold_report.read_text(encoding="utf-8")
    assert "確認待ち：新記事 I-89" in report and "判断待ち" not in report
    assert calls.tests == 1 and calls.slack == 1
    committed = {p.name for p in calls.commits[0][0]}
    assert {"interventions.csv", "diary.md", "processed.csv", src.name, "HOLD_REPORT.md"} == committed


def test_the_new_article_note_is_read_as_unconfirmed_by_the_report():
    sys.path.insert(0, str(ROOT / "experiment_2x2"))
    import summarize
    rec = hi.to_intervention({"date": "2026-12-24", "description": "新記事", "scope": "new_article",
                              "executor": "seo-agent（0a593b24）", "note": "公開 10:05"}, 99)
    assert summarize.new_article_overlap(rec) == ("unknown", [], [])


def test_files_are_read_oldest_first(env):
    calls = Calls()
    put(env, ["h-020,2026-12-24,後の変更,page 72,seo-agent（0a593b24）,no,0,0,"],
        name=f"handoff_20261224_120000_{CANON}.csv")
    put(env, ["h-010,2026-12-24,先の変更,page 72,seo-agent（0a593b24）,no,0,0,"],
        name=f"handoff_20261224_080000_{CANON}.csv")
    go(env, calls)
    rows = rows_of(env.interventions)
    assert [(r["intervention_id"], r["description"]) for r in rows[2:]] == [("I-88", "先の変更"), ("I-89", "後の変更")]


# --- 止まる場合(5種類) ---------------------------------------------------------
HOLD_CASES = {
    "touches_yes": (["h-1,2026-12-24,本文を修正,page 72,seo-agent（0a593b24）,yes,0,0,"], hi.R_TOUCHES),
    "touches_indirect": (["h-1,2026-12-24,リンクを移設,page 72,seo-agent（0a593b24）,indirect,0,0,"], hi.R_TOUCHES),
    "links_changed": (["h-1,2026-12-24,リンクを追加,page 72,seo-agent（0a593b24）,no,1,2,"], hi.R_LINKS),
    "other_session": (["h-1,2026-12-24,メタを修正,page 72,seo-agent（a2846ad4）,no,0,0,"], hi.R_SESSION),
    "bad_date": (["h-1,12/24,メタを修正,page 72,seo-agent（0a593b24）,no,0,0,"], hi.R_FORMAT),
    "bad_links": (["h-1,2026-12-24,メタを修正,page 72,seo-agent（0a593b24）,no,0,,"], hi.R_FORMAT),
}


@pytest.mark.parametrize("case", sorted(HOLD_CASES))
def test_files_that_need_a_decision_are_held(env, case):
    rows, kind = HOLD_CASES[case]
    calls = Calls()
    src = put(env, ["h-0,2026-12-24,問題のない行,page 83,seo-agent（0a593b24）,no,0,0,"] + rows)
    raw = src.read_text(encoding="utf-8")
    res = go(env, calls)
    assert res.recorded == [] and res.held == [(src.name, [kind])]
    # 1行でも当たればファイルごと記録しない
    assert env.interventions.read_text(encoding="utf-8") == INTERVENTIONS
    assert env.diary.read_text(encoding="utf-8") == DIARY and not env.processed.exists()
    assert not src.exists() and (env.hold_dir / src.name).read_text(encoding="utf-8") == raw
    report = env.hold_report.read_text(encoding="utf-8")
    assert f"判断待ち：seo-agent の渡し用のファイル {src.name}" in report and hi.REASON_TITLE[kind] in report
    assert "【効果測定チャットへ】" in report and rows[0] in report
    assert calls.tests == 0 and calls.slack == 1


def test_missing_columns_are_held(env):
    calls = Calls()
    src = put(env, ["h-1,2026-12-24,メタを修正,page 72,seo-agent（0a593b24）,no,0"],
              header="handoff_id,date,description,scope,executor,touches_pool46,links_to_pool46_before")
    res = go(env, calls)
    assert res.held == [(src.name, [hi.R_FORMAT])]
    assert "列が足りない：links_to_pool46_after, note" in env.hold_report.read_text(encoding="utf-8")


def test_a_file_name_from_another_session_is_held(env):
    calls = Calls()
    src = put(env, ["h-1,2026-12-24,メタを修正,page 72,seo-agent（0a593b24）,no,0,0,"],
              name="handoff_20261224_093000_a2846ad4.csv")
    assert go(env, calls).held == [(src.name, [hi.R_SESSION])]


def test_an_unreadable_canonical_line_holds_seo_agent_rows(env):
    calls = Calls()
    put(env, ["h-1,2026-12-24,メタを修正,page 72,seo-agent（0a593b24）,no,0,0,"])
    res = hi.run(env, now=NOW, canonical=lambda p: None, tests=calls.run_tests, sync=None, commit=calls.commit,
                 slack=calls.notify, log=lambda m: None)
    assert res.held and res.held[0][1] == [hi.R_SESSION]


def test_reports_are_always_held(env):
    calls = Calls()
    (env.outbox / "reports").mkdir()
    rep = env.outbox / "reports" / "overlap_20261224.md"
    rep.write_text("# 新記事の重なりの確認\n- 強：E20\n", encoding="utf-8")
    put(env, OK_ROWS[:1])
    res = go(env, calls)
    assert res.recorded and ("reports/overlap_20261224.md", [hi.R_REPORT]) in res.held
    assert not rep.exists() and (env.hold_dir / "reports" / rep.name).exists()
    report = env.hold_report.read_text(encoding="utf-8")
    assert "判断待ち：seo-agent の報告 overlap_20261224.md" in report and "報告の原文：" in report
    assert "- 強：E20" in report and calls.slack == 1


# --- 二度読まない ------------------------------------------------------------
def test_a_processed_file_is_not_read_twice(env):
    calls = Calls()
    src = put(env, OK_ROWS)
    go(env, calls)
    after_first = env.interventions.read_bytes(), env.diary.read_bytes()
    res = go(env, calls)
    assert res.skipped == [src.name] and res.recorded == [] and res.held == []
    assert (env.interventions.read_bytes(), env.diary.read_bytes()) == after_first
    assert calls.tests == 1 and len(calls.commits) == 1


def test_a_file_reusing_a_processed_id_is_held(env):
    calls = Calls()
    put(env, OK_ROWS[:1])
    go(env, calls)
    src = put(env, [OK_ROWS[0], "h-009,2026-12-24,別の変更,page 72,seo-agent（0a593b24）,no,0,0,"],
              name=f"handoff_20261224_110000_{CANON}.csv")
    res = go(env, calls)
    assert res.held == [(src.name, [hi.R_FORMAT])]
    assert "handoff_id の一部が処理済み：h-001" in env.hold_report.read_text(encoding="utf-8")


# --- テストが通らなければ元に戻る ---------------------------------------------------
def test_a_failing_test_run_restores_every_record(env):
    calls = Calls(passed=False)
    src = put(env, OK_ROWS)
    res = go(env, calls)
    assert res.recorded == [] and res.held == [(src.name, [hi.R_TESTS])]
    assert env.interventions.read_text(encoding="utf-8") == INTERVENTIONS
    assert env.diary.read_text(encoding="utf-8") == DIARY
    assert not env.processed.exists() and not (env.handoff_dir / src.name).exists()
    assert (env.hold_dir / src.name).exists() and not src.exists()
    report = env.hold_report.read_text(encoding="utf-8")
    assert hi.REASON_TITLE[hi.R_TESTS] in report and "1 failed" in report and "確認待ち" not in report
    assert calls.commits == [] and calls.slack == 1


# --- 試し実行・二重起動・正本の行 ------------------------------------------------------
def test_dry_run_changes_nothing(env):
    calls = Calls()
    good = put(env, OK_ROWS)
    bad = put(env, list(HOLD_CASES["links_changed"][0]), name=f"handoff_20261224_100000_{CANON}.csv")
    lines = []
    res = hi.run(env, dry_run=True, now=NOW, canonical=lambda p: CANON, tests=calls.run_tests, sync=None,
                 commit=calls.commit, slack=calls.notify, log=lines.append)
    assert res.recorded == [(good.name, [])] and res.held == [(bad.name, [hi.R_LINKS])]
    assert good.exists() and bad.exists() and not env.handoff_dir.exists()
    assert env.interventions.read_text(encoding="utf-8") == INTERVENTIONS
    assert calls.tests == 0 and calls.commits == [] and calls.slack == 0
    assert any("渡し用のファイル 2件" in x for x in lines)


def test_a_missing_outbox_does_nothing(env):
    calls = Calls()
    env.outbox.rmdir()
    res = go(env, calls)
    assert res.recorded == [] and res.held == [] and calls.commits == [] and calls.slack == 0


def test_a_second_run_does_not_start_while_the_first_holds_the_lock(tmp_path):
    lock = tmp_path / ".ingest.lock"
    hi.acquire_lock(lock)
    with pytest.raises(hi.IngestLocked):
        hi.acquire_lock(lock)
    hi.release_lock(lock)
    assert not lock.exists()


def test_a_stale_lock_is_replaced(tmp_path):
    lock = tmp_path / ".ingest.lock"
    lock.write_text('{"pid": 999999999, "started": "2026-12-24 00:00:00"}', encoding="utf-8")
    hi.acquire_lock(lock, log=lambda m: None)
    hi.release_lock(lock)
    assert not lock.exists()


def test_the_canonical_line_is_read_from_the_committed_claude_md():
    claude = ROOT.parent / "crosscom-seo-agent" / "CLAUDE.md"
    if not claude.exists():
        pytest.skip("seo-agent のリポジトリがこのPCに無い")
    got = hi.canonical_session(claude)
    assert got is not None and len(got) == 8


def test_the_config_points_at_the_seo_agent_repository():
    s = hi.load_settings()
    assert s.outbox.name == "handoff_outbox" and s.outbox.parent.name == "output"
    assert s.claude_md.name == "CLAUDE.md" and s.outbox.parent.parent == s.claude_md.parent
