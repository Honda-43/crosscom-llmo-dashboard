"""SerpApi で Google の AI Mode と AI Overview を取り、生の JSON と1プロンプト1行の表を残す(2026-12-25)。

    python src/collect_serpapi.py --limit 2          # 先頭の2本だけ
    python src/collect_serpapi.py --ids E05,E12      # 指定した本だけ
    python src/collect_serpapi.py --all              # 全46本(承認を得てから)

決まり:
- 既存の観測(collect_llm.py・experiment.py など)のコードも記録も使わない。読むのは質問文の一覧だけ。
- キーは .env の SERPAPI_API_KEY だけから読む。画面・ログ・保存するファイルに出さない
  (requests の例外の文には api_key 入りの URL が入るので、例外は型の名前だけを出す)。
- 送った回数を data/serpapi_usage.csv に「送る前に」1行ずつ記録し、その月の合計が MONTHLY_CAP に達したら止める。
  SerpApi 側の今月の使用数(account API・無料)と比べ、大きいほうを使う。
- 実行の前に毎回 SerpApi 側の残り回数を確かめ、MIN_LEFT_TO_START 回未満、または確かめられなければ動かさない
  (無料枠の月の切り替わりの日が、こちらの暦の月と違うことがあるため)。
  失敗した検索・キャッシュが返った検索も1回と数える(実際の消費より多めに数える側)。
- 自動の再試行はしない(回数を使うため)。同じ日にもう一度実行すると、取れていない分だけを取る。
- 応答は受け取ったバイト列のまま data/raw/serpapi/YYYYMMDD/ に置く:
    <ID>_ai_mode.json / <ID>_google.json / <ID>_ai_overview.json(page_token で取り直した分)
    失敗した応答は <名前>.error-HHMMSS.json
  表 summary.csv は、その日の生の JSON から毎回作り直す。
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
PROMPTS_FILE = ROOT / "config" / "prompts_experiment.csv"
RAW_DIR = ROOT / "data" / "raw" / "serpapi"
USAGE_FILE = ROOT / "data" / "serpapi_usage.csv"

SEARCH_URL = "https://serpapi.com/search.json"
ACCOUNT_URL = "https://serpapi.com/account.json"
COMMON = {"hl": "ja", "gl": "jp"}
MONTHLY_CAP = 230
MIN_LEFT_TO_START = 140          # 全46本の1周は最大138回
TIMEOUT_SECONDS = 120
SELF_DOMAIN = "cross-com.jp"
MENTION_TERMS = ("クロスコム", "Cross-com")
JST = timezone(timedelta(hours=9))

USAGE_HEADERS = ["sent_at_jst", "month", "prompt_id", "kind"]
SUMMARY_HEADERS = ["date", "prompt_id", "prompt"] + [
    f"{surface}_{col}" for surface in ("ai_mode", "ai_overview")
    for col in ("status", "text", "references", "reference_count", "self_url_count", "mentioned", "mentioned_terms")
] + ["ai_overview_via_page_token"]

# (HTTPの状態, 本文のバイト列)。通信できなければ例外
Fetch = Callable[[str, Dict[str, str]], Tuple[int, bytes]]


class Stop(Exception):
    """残りを取らずに止める(上限・有料プラン・キーなど)。"""


def load_key(path: Path = ENV_FILE) -> str:
    from dotenv import dotenv_values

    key = (dotenv_values(path).get("SERPAPI_API_KEY") or "").strip()
    if not key:
        raise Stop(".env の SERPAPI_API_KEY が空です")
    return key


def load_prompts(path: Path = PROMPTS_FILE) -> List[Dict[str, str]]:
    with open(path, encoding="utf-8", newline="") as fh:
        return [{"id": r["id"], "prompt": r["prompt"]} for r in csv.DictReader(fh)]


def http_get(url: str, params: Dict[str, str]) -> Tuple[int, bytes]:
    import requests

    res = requests.get(url, params=params, timeout=TIMEOUT_SECONDS)
    return res.status_code, res.content


# ---- 回数 ----

class Usage:
    """その月に送った回数。手元の記録と SerpApi 側の数の大きいほうを使う。"""

    def __init__(self, month: str, path: Path, account_used: Optional[int] = None):
        self.month, self.path = month, path
        logged = 0
        if path.exists():
            with open(path, encoding="utf-8", newline="") as fh:
                logged = sum(1 for r in csv.DictReader(fh) if r["month"] == month)
        self.used = max(logged, account_used or 0)
        self.sent = 0

    def spend(self, prompt_id: str, kind: str) -> None:
        if self.used >= MONTHLY_CAP:
            raise Stop(f"{self.month} の検索回数が上限 {MONTHLY_CAP} 回に達しました")
        new = not self.path.exists()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh, lineterminator="\n")
            if new:
                writer.writerow(USAGE_HEADERS)
            writer.writerow([datetime.now(JST).isoformat(timespec="seconds"), self.month, prompt_id, kind])
        self.used += 1
        self.sent += 1


def account_status(key: str, fetch: Fetch) -> Optional[Dict[str, Any]]:
    """今月の使用数・残り・プラン(この確認は回数に入らない)。読めなければ None。応答は key を含むので保存しない。"""
    try:
        code, body = fetch(ACCOUNT_URL, {"api_key": key})
        data = json.loads(body)
    except Exception as exc:  # noqa: BLE001 - 文に URL(キー入り)が入るので型だけ出す
        print(f"[warn] 残り回数を確かめられません({type(exc).__name__})")
        return None
    if code != 200 or not isinstance(data, dict):
        print(f"[warn] 残り回数を確かめられません(HTTP {code})")
        return None
    wanted = ("plan_name", "plan_monthly_price", "searches_per_month", "this_month_usage", "total_searches_left")
    return {k: data.get(k) for k in wanted}


# ---- 応答の読み取り ----

def is_self_url(url: str) -> bool:
    try:
        host = (urlsplit(str(url).strip()).hostname or "").lower()
    except ValueError:
        return False
    return host == SELF_DOMAIN or host.endswith("." + SELF_DOMAIN)


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def mentioned_terms(text: str) -> List[str]:
    folded = _fold(text)
    return [t for t in MENTION_TERMS if _fold(t) in folded]


# 本文ではない(URL・強調語の重複・画像など)ので読まない項目
# 表は table・detailed・formatted の3つの形で同じ中身が返るので、table だけを読む
_NOT_TEXT = {"type", "references", "reference_indexes", "snippet_links", "snippet_highlighted_words", "link",
             "serpapi_link", "thumbnail", "image", "images", "source", "source_icon", "video", "formatted", "detailed",
             "products", "header_images", "top_stories", "page_token"}


def block_text(node: Any) -> List[str]:
    """text_blocks の入れ子(見出し・段落・箇条書き・表・比較)から本文だけを順に集める。"""
    if isinstance(node, str):
        return [node.strip()] if node.strip() else []
    if isinstance(node, list):
        return [line for item in node for line in block_text(item)]
    if isinstance(node, dict):
        return [line for k, v in node.items() if k not in _NOT_TEXT for line in block_text(v)]
    return []


def parse_answer(answer: Dict[str, Any]) -> Dict[str, Any]:
    text = "\n".join(block_text(answer.get("text_blocks") or []))
    if not text:
        text = str(answer.get("reconstructed_markdown") or "")
    refs = [{"title": r.get("title") or "", "link": r.get("link") or "", "source": r.get("source") or "",
             "is_cross_com": int(is_self_url(r.get("link") or ""))} for r in answer.get("references") or []]
    terms = mentioned_terms(text)
    return {"text": text, "references": json.dumps(refs, ensure_ascii=False), "reference_count": len(refs),
            "self_url_count": sum(r["is_cross_com"] for r in refs),
            "mentioned": int(bool(terms)), "mentioned_terms": "|".join(terms)}


def error_of(kind: str, code: int, data: Any) -> str:
    """失敗ならその理由、成功なら空。"""
    if not isinstance(data, dict):
        return f"HTTP {code}・JSON ではない応答"
    status = (data.get("search_metadata") or {}).get("status")
    if code != 200 or status == "Error":
        return str(data.get("error") or f"HTTP {code}")
    if kind == "google":            # 検索結果が0件の error は「AI Overview なし」の成功として扱う
        return ""
    answer = data if kind == "ai_mode" else (data.get("ai_overview") or {})
    if data.get("error") or answer.get("error"):
        return str(data.get("error") or answer.get("error"))
    return "" if answer.get("text_blocks") or answer.get("reconstructed_markdown") else "本文が無い応答"


# ---- 取得 ----

class Collector:
    def __init__(self, key: str, day_dir: Path, usage: Usage, fetch: Fetch):
        self.key, self.dir, self.usage, self.fetch = key, day_dir, usage, fetch
        self.token_refetches = 0

    def _load(self, name: str) -> Optional[Dict[str, Any]]:
        path = self.dir / f"{name}.json"
        return json.loads(path.read_bytes()) if path.exists() else None

    def _get(self, prompt_id: str, kind: str, params: Dict[str, str]) -> Optional[Dict[str, Any]]:
        self.usage.spend(prompt_id, kind)
        name = f"{prompt_id}_{kind}"
        try:
            code, body = self.fetch(SEARCH_URL, {**params, "api_key": self.key})
        except Exception as exc:  # noqa: BLE001 - 文に URL(キー入り)が入るので型だけ出す
            print(f"[fail] {name}: 通信の失敗({type(exc).__name__})")
            return None
        if self.key.encode() in body:
            raise Stop(f"{name}: 応答に API キーが含まれるため保存しません")
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        error = error_of(kind, code, data)
        suffix = f".error-{datetime.now(JST):%H%M%S}" if error else ""
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / f"{name}{suffix}.json").write_bytes(body)
        print(f"[fail] {name}: {error}" if error else f"[ok] {name}")
        if code in (401, 403, 429):  # キーの誤り・枠切れ。続けても同じなので止める
            raise Stop(f"SerpApi が HTTP {code} を返しました")
        return None if error else data

    def collect(self, prompt: Dict[str, str]) -> None:
        pid, query = prompt["id"], {"q": prompt["prompt"], **COMMON}
        if self._load(f"{pid}_ai_mode") is None:
            self._get(pid, "ai_mode", {"engine": "google_ai_mode", **query})
        google = self._load(f"{pid}_google")
        if google is not None and (not page_token(google) or self._load(f"{pid}_ai_overview") is not None):
            return
        # page_token は約1分で切れるので、取り直しが済んでいなければ検索からやり直す
        google = self._get(pid, "google", {"engine": "google", **query})
        if google is not None and page_token(google):
            self.token_refetches += 1
            self._get(pid, "ai_overview", {"engine": "google_ai_overview", "page_token": page_token(google)})


def page_token(google: Dict[str, Any]) -> str:
    return str((google.get("ai_overview") or {}).get("page_token") or "")


def summary_row(date: str, prompt: Dict[str, str], day_dir: Path) -> Dict[str, Any]:
    """1プロンプト1行。status は ok / none(AI Overview が出なかった) / missing(取れていない)。"""
    def load(kind: str) -> Optional[Dict[str, Any]]:
        path = day_dir / f"{prompt['id']}_{kind}.json"
        return json.loads(path.read_bytes()) if path.exists() else None

    row: Dict[str, Any] = {"date": date, "prompt_id": prompt["id"], "prompt": prompt["prompt"]}

    def put(surface: str, status: str, answer: Optional[Dict[str, Any]]) -> None:
        row[f"{surface}_status"] = status
        if answer is not None:
            row.update({f"{surface}_{k}": v for k, v in parse_answer(answer).items()})

    mode = load("ai_mode")
    put("ai_mode", "ok" if mode else "missing", mode)

    google, refetched = load("google"), load("ai_overview")
    inline = (google or {}).get("ai_overview") or {}
    via_token = bool(google and page_token(google))
    answer = (refetched or {}).get("ai_overview") if via_token and refetched else inline
    if google is None:
        put("ai_overview", "missing", None)
    elif not inline:
        put("ai_overview", "none", None)
    elif answer.get("text_blocks"):
        put("ai_overview", "ok", answer)
    else:
        put("ai_overview", "missing", None)
    row["ai_overview_via_page_token"] = int(via_token)
    return row


def write_summary(date: str, prompts: List[Dict[str, str]], day_dir: Path) -> List[Dict[str, Any]]:
    """その日に生のファイルが1つでもある本を、一覧の順に全部書き直す。"""
    rows = [summary_row(date, p, day_dir) for p in prompts if any(day_dir.glob(f"{p['id']}_*.json"))]
    if rows:
        with open(day_dir / "summary.csv", "w", encoding="utf-8-sig", newline="") as fh:
            writer = csv.DictWriter(fh, SUMMARY_HEADERS, restval="", lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    return rows


def run(targets: List[Dict[str, str]], prompts: List[Dict[str, str]], key: str, fetch: Fetch = http_get,
        now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    now = now or datetime.now(JST)
    date, day_dir = f"{now:%Y%m%d}", RAW_DIR / f"{now:%Y%m%d}"
    account = account_status(key, fetch)
    if account is None:
        raise Stop("SerpApi 側の残り回数を確かめられないため、動かしません")
    print("SerpApi:", json.dumps(account, ensure_ascii=False))
    if (account["plan_monthly_price"] or 0) > 0:
        raise Stop("有料プランのキーです。有料のプランは使わない決まりのため止めます")
    left = account["total_searches_left"]
    if not isinstance(left, int) or left < MIN_LEFT_TO_START:
        raise Stop(f"SerpApi 側の残りが {left} 回で、{MIN_LEFT_TO_START} 回未満のため動かしません")
    usage = Usage(f"{now:%Y-%m}", USAGE_FILE, account.get("this_month_usage"))
    print(f"今月の使用 {usage.used} 回 / 上限 {MONTHLY_CAP} 回")
    collector = Collector(key, day_dir, usage, fetch)
    try:
        for prompt in targets:
            collector.collect(prompt)
    except Stop as exc:
        print(f"[stop] {exc}。残りは取りません")
    rows = write_summary(date, prompts, day_dir)
    ids = {p["id"] for p in targets}
    mine = [r for r in rows if r["prompt_id"] in ids]
    print(f"対象 {len(targets)} 本 / AI Mode 成功 {sum(r['ai_mode_status'] == 'ok' for r in mine)} / "
          f"AI Overview 成功 {sum(r['ai_overview_status'] == 'ok' for r in mine)}・"
          f"出なかった {sum(r['ai_overview_status'] == 'none' for r in mine)}")
    print(f"page_token での取り直し {collector.token_refetches} 回 / 今回送った回数 {usage.sent} 回 / "
          f"今月の合計 {usage.used} 回")
    print(f"保存先 {day_dir}")
    return mine


def main() -> int:
    parser = argparse.ArgumentParser(description="SerpApi で AI Mode・AI Overview を取る")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--limit", type=int, help="先頭から何本")
    group.add_argument("--ids", help="カンマ区切りのプロンプトID")
    group.add_argument("--all", action="store_true", help="全部")
    args = parser.parse_args()
    prompts = load_prompts()
    if args.ids:
        ids = [i.strip() for i in args.ids.split(",") if i.strip()]
        unknown = set(ids) - {p["id"] for p in prompts}
        if unknown:
            parser.error(f"一覧に無いID: {', '.join(sorted(unknown))}")
        targets = [p for p in prompts if p["id"] in ids]
    else:
        targets = prompts if args.all else prompts[:max(args.limit, 0)]
    try:
        run(targets, prompts, load_key())
    except Stop as exc:
        print(f"[stop] {exc}")
        return 1
    return 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(main())
