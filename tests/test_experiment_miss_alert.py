"""実験の観測の欠測の見張り(src/experiment_miss_alert.py)のテスト(2026-12-24).

作り物の行だけを使う(シート・Slack には触れない)。
- 欠測が計画の半分以上なら Slack に送り、終了コード 1(ワークフローを失敗にする)
- 半分未満なら送らず 0
- 行の数と error 列だけを見る(cited_article などは読み込んだ直後に捨てる)
- 見張りのファイルは observation_lock の対象に入れない
"""
import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import experiment_miss_alert as ma  # noqa: E402

DAY = "2026-12-24"
PLAN = [f"E{n:02d}" for n in range(15, 29)]          # 14本
Q429 = ("429 RESOURCE_EXHAUSTED. {'error': {'code': 429, 'message': 'You exceeded your current quota, "
        "please check your plan and billing details.', 'status': 'RESOURCE_EXHAUSTED'}}")
Q429_DAY = Q429 + " quotaId: GenerateRequestsPerDayPerProjectPerModel-FreeTier"


def row(eid, error="", day=DAY, model="gemini", cited="1"):
    return {"date": day, "experiment_id": eid, "model": model, "error": error, "cited_article": cited,
            "answer_text": "作り物"}


def run(rows, plan=PLAN):
    sent = []
    code = ma.run(DAY, plan, rows, send=lambda t: sent.append(t) or True)
    return code, sent


def test_all_missing_with_429_alerts_and_fails():
    code, sent = run([row(e, Q429) for e in PLAN])
    assert code == 1
    assert sent == [f"実験の観測で欠測：計画14本・欠測14本・理由429（種類不明・quotaId なし） 14本（{DAY}）"]


def test_half_missing_alerts():
    rows = [row(e, Q429_DAY) for e in PLAN[:7]] + [row(e) for e in PLAN[7:]]
    code, sent = run(rows)
    assert code == 1 and "計画14本・欠測7本・理由429（1日あたりの上限） 7本" in sent[0]


def test_less_than_half_missing_does_not_alert():
    rows = [row(e, "503 UNAVAILABLE") for e in PLAN[:6]] + [row(e) for e in PLAN[6:]]
    assert run(rows) == (0, [])


def test_no_rows_at_all_counts_as_missing():
    code, sent = run([row(e, day="2026-12-23") for e in PLAN])
    assert code == 1 and f"欠測14本・理由{ma.NO_ROW} 14本" in sent[0]


def test_claude_rows_and_other_days_are_ignored():
    rows = [row(e) for e in PLAN] + [row(e, Q429, model="claude") for e in PLAN] + [row("E15", Q429, day="2026-12-23")]
    assert run(rows) == (0, [])


def test_a_day_without_a_plan_does_nothing():
    assert run([], plan=[]) == (0, [])


def test_only_the_row_count_columns_are_kept():
    kept = ma.only_needed([row("E15", cited="1")])
    assert kept == [{"date": DAY, "experiment_id": "E15", "model": "gemini", "error": ""}]


def test_the_csv_reader_drops_other_columns(tmp_path):
    path = tmp_path / "rows.csv"
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(row("E15")))
        w.writeheader()
        w.writerows(row(e, Q429) for e in PLAN)
    rows = ma.read_csv(str(path))
    assert all(set(r) == set(ma.KEEP) for r in rows)
    assert ma.run(DAY, PLAN, rows, send=lambda t: True) == 1


def test_a_failed_slack_post_still_fails_the_workflow():
    def boom(text):
        raise RuntimeError("slack down")
    assert ma.run(DAY, PLAN, [row(e, Q429) for e in PLAN], send=boom) == 1


def test_the_watch_files_are_not_in_the_observation_lock():
    lock = (ROOT / "config" / "observation_lock.yaml").read_text(encoding="utf-8")
    assert "experiment_miss_alert" not in lock


def test_the_workflow_runs_after_the_experiment_and_reads_only_the_sheet():
    wf = (ROOT / ".github" / "workflows" / "experiment_miss_alert.yml").read_text(encoding="utf-8")
    assert "cron: '0 2 * * *'" in wf and "python experiment_miss_alert.py" in wf
    assert "GEMINI_API_KEY" not in wf and "contents: read" in wf
