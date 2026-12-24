# -*- coding: utf-8 -*-
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))
import experiment_obs_count as c

def R(day, eid, err="", model="gemini"):
    return {"date": day, "experiment_id": eid, "model": model, "error": err}

def test_count_ok_unique_and_reasons():
    rows = [R("2026-09-15", "E1"), R("2026-09-15", "E1"), R("2026-09-15", "E2", "429 RESOURCE_EXHAUSTED PerDay"),
            R("2026-09-15", "E3", "503 UNAVAILABLE"), R("2026-09-15", "E3"), R("2026-09-15", "E9", model="claude")]
    d = c.count_day("2026-09-15", rows)
    assert d["got"] == 2 and d["rows"] == 5          # E1・E3 が取れた。claude は数えない
    assert d["reasons"] == {"429（1日あたりの上限）": 1}  # E3 は取れたので理由に入れない

def test_zero_decrease_and_alert(tmp_path):
    rows = [R("2026-09-15", f"E{i}") for i in range(3)] + [R("2026-09-16", "E1")] + \
           [R("2026-09-17", "E1", "429 quota")]
    sent = []
    out = tmp_path / "x.csv"
    assert c.run("2026-09-18", rows, lambda d: 14, str(out), send=sent.append) == 0
    t = c.build("2026-09-18", rows, lambda d: 14)
    assert [r["got"] for r in t] == [3, 1, 0, 0]
    assert [r["decreased"] for r in t] == [0, 1, 1, 0]
    assert [r["zero"] for r in t] == [0, 0, 1, 1]
    assert t[3]["reasons"].startswith("行なし")
    assert c.zero_streak(t) == 2
    assert len(sent) == 1 and "本田さんへ" in sent[0] and "2日続いて" in sent[0]
    assert out.read_text(encoding="utf-8").splitlines()[0] == "date,got,planned,rows,zero,decreased,reasons"

def test_no_alert_when_no_plan_or_got():
    t = c.build("2026-09-16", [], lambda d: 0)
    assert t[-1]["zero"] == 0 and t[-1]["reasons"] == "" and c.alert_text(t) is None
