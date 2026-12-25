"""SerpApi の取得(src/collect_serpapi.py)。本物の API は呼ばない。"""
import csv
import json
from datetime import datetime

import pytest

import collect_serpapi as cs

KEY = "secret-key-123"
NOW = datetime(2026, 12, 25, 17, 0, tzinfo=cs.JST)
PROMPTS = [{"id": "E01", "prompt": "質問1"}, {"id": "E02", "prompt": "質問2"}]
ANSWER = {"text_blocks": [{"type": "paragraph", "snippet": "本文", "snippet_links": [{"link": "https://cross-com.jp/x"}]},
                          {"type": "list", "list": [{"title": "項目", "snippet": "ＣＲＯＳＳ－ＣＯＭの例"}]}],
          "references": [{"title": "A", "link": "https://www.cross-com.jp/a/", "source": "S", "index": 0},
                         {"title": "B", "link": "https://notcross-com.jp/", "source": "T", "index": 1}]}


class Fake:
    def __init__(self, google, used=0, price=0, mode=None, left=250):
        self.google, self.used, self.price, self.mode, self.calls = google, used, price, mode or ANSWER, []
        self.left = left

    def __call__(self, url, params):
        assert params["api_key"] == KEY
        if url == cs.ACCOUNT_URL:
            return 200, json.dumps({"api_key": KEY, "this_month_usage": self.used,
                                    "plan_monthly_price": self.price, "total_searches_left": self.left}).encode()
        self.calls.append({k: v for k, v in params.items() if k != "api_key"})
        body = {"google_ai_mode": self.mode, "google": self.google,
                "google_ai_overview": {"ai_overview": ANSWER}}[params["engine"]]
        return 200, json.dumps(body, indent=3).encode()


@pytest.fixture(autouse=True)
def _dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(cs, "RAW_DIR", tmp_path / "raw")
    monkeypatch.setattr(cs, "USAGE_FILE", tmp_path / "usage.csv")


def go(fetch, targets=PROMPTS[:1]):
    return cs.run(targets, PROMPTS, KEY, fetch, NOW)


def test_page_token_is_followed_and_raw_is_untouched(tmp_path, capsys):
    fake = Fake({"ai_overview": {"page_token": "tok"}})
    row = go(fake)[0]
    assert [c["engine"] for c in fake.calls] == ["google_ai_mode", "google", "google_ai_overview"]
    assert all((c["hl"], c["gl"], c["q"]) == ("ja", "jp", "質問1") for c in fake.calls[:2])
    assert fake.calls[2] == {"engine": "google_ai_overview", "page_token": "tok"}
    assert (row["ai_overview_status"], row["ai_overview_via_page_token"]) == ("ok", 1)
    day = tmp_path / "raw" / "20261225"
    assert (day / "E01_ai_mode.json").read_bytes() == json.dumps(ANSWER, indent=3).encode()
    assert KEY not in capsys.readouterr().out
    assert all(KEY.encode() not in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file())
    # 同じ日の2回目は、取れているものを取り直さない
    again = Fake({"ai_overview": {"page_token": "tok"}})
    go(again)
    assert again.calls == []


def test_inline_overview_and_no_overview_do_not_refetch():
    fake = Fake({"ai_overview": ANSWER})
    assert go(fake)[0]["ai_overview_status"] == "ok" and len(fake.calls) == 2
    fake = Fake({"organic_results": []})
    assert go(fake, PROMPTS[1:])[0]["ai_overview_status"] == "none" and len(fake.calls) == 2


def test_text_references_and_marks():
    got = cs.parse_answer(ANSWER)
    assert got["text"] == "本文\n項目\nＣＲＯＳＳ－ＣＯＭの例"
    assert [r["is_cross_com"] for r in json.loads(got["references"])] == [1, 0]
    assert (got["self_url_count"], got["mentioned"], got["mentioned_terms"]) == (1, 1, "Cross-com")
    # 本文に付いたリンクの URL だけでは「言及」にしない
    assert cs.parse_answer({"text_blocks": ANSWER["text_blocks"][:1]})["mentioned"] == 0


def test_stops_at_monthly_cap(tmp_path, capsys):
    fake = Fake({"ai_overview": ANSWER}, used=cs.MONTHLY_CAP - 1)
    rows = go(fake, PROMPTS)
    assert len(fake.calls) == 1 and "[stop]" in capsys.readouterr().out
    assert (rows[0]["ai_mode_status"], rows[0]["ai_overview_status"]) == ("ok", "missing")
    # 手元の記録だけでも止まる
    with open(cs.USAGE_FILE, "a", encoding="utf-8", newline="") as fh:
        csv.writer(fh).writerows([["", "2026-12", "E01", "google"]] * cs.MONTHLY_CAP)
    fake = Fake({}, used=0)
    go(fake, PROMPTS)
    assert fake.calls == []


def test_paid_plan_is_refused():
    fake = Fake({}, price=75)
    with pytest.raises(cs.Stop):
        go(fake)
    assert fake.calls == []


def test_failures_do_not_leak_key_and_errors_are_kept_apart(tmp_path, capsys):
    def broken(url, params):
        if url == cs.ACCOUNT_URL:
            return 200, b'{"total_searches_left": 250}'
        raise RuntimeError(f"{url}?api_key={params['api_key']}")
    go(broken)
    assert KEY not in capsys.readouterr().out
    go(Fake({"ai_overview": ANSWER}, mode={"error": "だめ"}))
    names = sorted(p.name for p in (tmp_path / "raw" / "20261225").glob("E01_ai_mode*"))
    assert len(names) == 1 and ".error-" in names[0]


def test_table_is_read_once():
    block = {"type": "table", "table": [["観点", "SDR"]], "detailed": [[{"snippet": "観点"}, {"snippet": "SDR"}]],
             "formatted": [{"観点": "SDR"}]}
    assert cs.block_text([block]) == ["観点", "SDR"]


def test_does_not_start_without_enough_searches_left(tmp_path, capsys):
    for left in (cs.MIN_LEFT_TO_START - 1, None):
        fake = Fake({}, left=left)
        with pytest.raises(cs.Stop):
            go(fake)
        assert fake.calls == []
    go(Fake({"ai_overview": ANSWER}, left=cs.MIN_LEFT_TO_START))      # ちょうど140回なら動く

    def unreachable(url, params):
        raise RuntimeError(f"{url}?api_key={params['api_key']}")
    with pytest.raises(cs.Stop):
        go(unreachable)
    assert KEY not in capsys.readouterr().out
