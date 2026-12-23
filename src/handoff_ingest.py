# -*- coding: utf-8 -*-
"""handoff_ingest.py — seo-agent の渡し用の行を interventions.csv に自動で取り込む(2026-12-23・本田さん決定).

本田さんが渡し用の行を効果測定チャットへ貼る手間をなくす。seo-agent が output/handoff_outbox/ に置いた
渡し用のファイルを、決まりに当てはまるものだけ自動で記録し、判断の要るものは止めて HOLD_REPORT.md に回す。
設定は config/handoff.yaml。Windows のタスク スケジューラ(crosscom_handoff_ingest)が30分ごとに動かす。

自動で記録するファイル(すべて満たすもの)
  - すべての行が touches_pool46=no
  - すべての行で links_to_pool46_before と after が同じ(または両方 n/a)
  - executor の sessionId が、seo-agent の commit 済みの CLAUDE.md の正本の行と一致(executor が本田さんの行は可)
  - 列がそろい、date が日付として読める
止めるファイル(記録せず output/handoff/hold/ に移す)
  - touches_pool46 が yes または indirect の行がある／凍結46本へのリンクの本数が前後で違う行がある
  - executor の sessionId が正本と合わない／列が足りない・読めない
  - outbox の reports/ に置かれた報告(判断が要るため、すべて止める)
  止めたときは HOLD_REPORT.md に効果測定チャットへそのまま貼れる文を書き、Slack に知らせる

記録のしかた(これまでの手作業の決まりと同じ)
  - interventions.csv に追記。ID は既存の最大番号の次から
  - scope に URL がある行は scope=site_content とし、URL は note の先頭に「対象：〈URL〉。」として移す
  - scope=new_article の行は note の末尾に「実験用プロンプトとの重なり：要確認」を入れ、HOLD_REPORT.md に確認待ちとして載せる
  - 元のファイルを output/handoff/ に写し(バイト単位で同じことを確かめる)、日誌に1行ずつ記録する
  - pytest を全部走らせ、通れば触れたファイルだけを commit・push。通らなければ記録を元に戻して止める

組ごとの数字は一切出さない・読まない(このスクリプトは割付も観測も読まない)。

usage:
  python src/handoff_ingest.py            # 取り込み(タスク スケジューラから)
  python src/handoff_ingest.py --dry-run  # 何件あってどう判定されるかだけを出す(何も書かない・動かさない)
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = ROOT / "config" / "handoff.yaml"
HANDOFF_DIR = ROOT / "output" / "handoff"
INTERVENTIONS_FILE = ROOT / "output" / "interventions.csv"
DIARY_FILE = ROOT / "output" / "reports" / "experiment47_diary.md"
JST = dt.timezone(dt.timedelta(hours=9), name="JST")

COLUMNS = ["handoff_id", "date", "description", "scope", "executor", "touches_pool46",
           "links_to_pool46_before", "links_to_pool46_after", "note"]
INTERVENTION_FIELDS = ["date", "intervention_id", "description", "scope", "executor", "touches_pool46", "note"]
PROCESSED_FIELDS = ["handoff_id", "file", "sha256", "intervention_id", "processed_at"]
FILE_RE = re.compile(r"^handoff_(\d{8})_(\d{6})_([0-9a-f]{8})\.csv$")
CANONICAL_RE = re.compile(r"正本：\*\*seo-agent（([0-9a-f]{8})）\*\*")
SESSION_RE = re.compile(r"[（(]([0-9a-f]{8})[）)]")
URL_RE = re.compile(r"https?://[^\s,、。・（）()]+")
NA = "n/a"
NEW_ARTICLE_SCOPE = "new_article"
OVERLAP_PENDING = "実験用プロンプトとの重なり：要確認"
SLACK_TEXT = "判断待ちあり：HOLD_REPORT.md を効果測定チャットへ"

# 止める理由の種類(HOLD_REPORT.md とテストで使う)
R_TOUCHES = "touches_pool46"
R_LINKS = "links"
R_SESSION = "session"
R_FORMAT = "format"
R_REPORT = "report"
R_TESTS = "tests"
R_GIT = "git"
REASON_TITLE = {
    R_TOUCHES: "touches_pool46 が yes または indirect の行がある",
    R_LINKS: "凍結46本へのリンクの本数が前後で違う行がある",
    R_SESSION: "executor の sessionId が seo-agent の正本と合わない",
    R_FORMAT: "列が足りない・読めない",
    R_REPORT: "outbox の reports/ に置かれた報告(判断が要る)",
    R_TESTS: "記録した後の pytest が通らなかったため、記録を元に戻した",
    R_GIT: "commit・push ができなかった",
}


# --------------------------------------------------------------------------
# 設定
# --------------------------------------------------------------------------
@dataclass
class Settings:
    outbox: Path
    claude_md: Path
    slack: str = ""
    handoff_dir: Path = HANDOFF_DIR
    interventions: Path = INTERVENTIONS_FILE
    diary: Path = DIARY_FILE
    repo: Path = ROOT

    @property
    def processed(self) -> Path:
        return self.handoff_dir / "processed.csv"

    @property
    def hold_dir(self) -> Path:
        return self.handoff_dir / "hold"

    @property
    def hold_report(self) -> Path:
        return self.handoff_dir / "HOLD_REPORT.md"

    @property
    def lock(self) -> Path:
        return self.handoff_dir / ".ingest.lock"


def load_settings(path: Path = CONFIG_FILE) -> Settings:
    import yaml
    cfg = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    return Settings(outbox=Path(cfg["seo_agent_outbox"]), claude_md=Path(cfg["seo_agent_claude_md"]),
                    slack=str(cfg.get("slack") or "").strip())


# --------------------------------------------------------------------------
# 二重起動を防ぐ印(experiment_2x2/rerandomize.py と同じ仕組み)
# --------------------------------------------------------------------------
class IngestLocked(Exception):
    """別の取り込みが動いている。"""


def pid_alive(pid: int) -> bool:
    """そのプロセスがまだ動いているか。Windows では os.kill(pid, 0) がプロセスを終了させてしまうので使わない。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259                            # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def acquire_lock(path: Path, log=print) -> Path:
    """印を作る。別のプロセスが動いていれば IngestLocked。動いていないプロセスの印は置き換える。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    info = {"pid": os.getpid(), "started": time.strftime("%Y-%m-%d %H:%M:%S"), "argv": " ".join(sys.argv)}
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                held = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                held = {}
            if pid_alive(int(held.get("pid") or 0)):
                raise IngestLocked(f"{path} がある：プロセス {held.get('pid')}（{held.get('started', '?')} 開始）が"
                                   "取り込み中。2つ目は起動しない")
            log(f"[warn] 動いていないプロセス {held.get('pid')} の印が残っていたので置き換える: {path}")
            path.unlink()
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(info, fh, ensure_ascii=False)
        return path
    raise IngestLocked(f"{path} を作れない")


def release_lock(path: Path) -> None:
    """自分の印だけを消す。"""
    try:
        held = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if int(held.get("pid") or 0) == os.getpid():
        path.unlink()


# --------------------------------------------------------------------------
# 正本の sessionId(commit 済みの CLAUDE.md)
# --------------------------------------------------------------------------
def _no_window() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def canonical_session(claude_md: Path) -> Optional[str]:
    """seo-agent の commit 済み(HEAD)の CLAUDE.md の「正本：**seo-agent（xxxxxxxx）**」の8文字。読めなければ None。"""
    repo = claude_md.parent
    try:
        out = subprocess.run(["git", "-C", str(repo), "show", f"HEAD:{claude_md.name}"], capture_output=True,
                             check=True, creationflags=_no_window()).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.CalledProcessError):
        return None
    found = set(CANONICAL_RE.findall(out))
    return found.pop() if len(found) == 1 else None


# --------------------------------------------------------------------------
# 判定
# --------------------------------------------------------------------------
@dataclass
class Judgement:
    path: Path
    rows: List[Dict[str, str]] = field(default_factory=list)
    reasons: List[Tuple[str, str]] = field(default_factory=list)    # (種類, 説明)
    raw: bytes = b""

    @property
    def ok(self) -> bool:
        return not self.reasons

    @property
    def ids(self) -> List[str]:
        return [r.get("handoff_id", "") for r in self.rows]


def _is_date(text: str) -> bool:
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text or ""):
        return False
    try:
        dt.date.fromisoformat(text)
        return True
    except ValueError:
        return False


def _links(text: str) -> Optional[object]:
    """リンクの本数。数なら int、n/a なら NA、読めなければ None。"""
    t = (text or "").strip()
    if t.lower() == NA:
        return NA
    return int(t) if re.fullmatch(r"\d+", t) else None


def is_honda(executor: str) -> bool:
    return (executor or "").strip().startswith("本田")


def judge(path: Path, canonical: Optional[str]) -> Judgement:
    """1つのファイルを読み、自動で記録できるかを決める。理由が1つでもあれば止める。"""
    j = Judgement(path=path)
    add = lambda kind, text: j.reasons.append((kind, text))  # noqa: E731
    try:
        j.raw = path.read_bytes()
        text = j.raw.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        add(R_FORMAT, f"ファイルが読めない（{e!r}）")
        return j
    m = FILE_RE.match(path.name)
    if not m:
        add(R_FORMAT, "ファイル名が handoff_YYYYMMDD_HHMMSS_<sessionId先頭8文字>.csv の形でない")
    reader = csv.DictReader(io.StringIO(text))
    header = reader.fieldnames or []
    missing = [c for c in COLUMNS if c not in header]
    if missing:
        add(R_FORMAT, f"列が足りない：{', '.join(missing)}")
        return j
    try:
        j.rows = [dict(r) for r in reader]
    except csv.Error as e:
        add(R_FORMAT, f"CSV として読めない（{e}）")
        return j
    if not j.rows:
        add(R_FORMAT, "行が無い")
    seen = set()
    for n, r in enumerate(j.rows, start=1):
        if None in r or any(v is None for v in r.values()):
            add(R_FORMAT, f"{n}行目：列の数が見出しと合わない")
            continue
        hid = (r.get("handoff_id") or "").strip()
        label = f"{n}行目（{hid or 'handoff_id なし'}）"
        if not hid:
            add(R_FORMAT, f"{label}：handoff_id が空")
        elif hid in seen:
            add(R_FORMAT, f"{label}：handoff_id が同じファイルの中で重なっている")
        seen.add(hid)
        if not _is_date((r.get("date") or "").strip()):
            add(R_FORMAT, f"{label}：date が日付（YYYY-MM-DD）として読めない：{r.get('date')!r}")
        for col in ("description", "scope", "executor"):
            if not (r.get(col) or "").strip():
                add(R_FORMAT, f"{label}：{col} が空")
        touch = (r.get("touches_pool46") or "").strip().lower()
        if touch in ("yes", "indirect"):
            add(R_TOUCHES, f"{label}：touches_pool46={touch}")
        elif touch != "no":
            add(R_FORMAT, f"{label}：touches_pool46 が yes／no／indirect のどれでもない：{r.get('touches_pool46')!r}")
        before, after = _links(r.get("links_to_pool46_before")), _links(r.get("links_to_pool46_after"))
        if before is None or after is None:
            add(R_FORMAT, f"{label}：links_to_pool46_before／after が数でも n/a でもない："
                          f"{r.get('links_to_pool46_before')!r}→{r.get('links_to_pool46_after')!r}")
        elif before != after:
            add(R_LINKS, f"{label}：凍結46本へのリンク {before}→{after}")
        executor = (r.get("executor") or "").strip()
        if executor and not is_honda(executor):
            sess = SESSION_RE.findall(executor)
            if canonical is None:
                add(R_SESSION, f"{label}：seo-agent の commit 済みの CLAUDE.md から正本の sessionId が読めない")
            elif sess != [canonical]:
                add(R_SESSION, f"{label}：executor「{executor}」が正本 seo-agent（{canonical}）と合わない")
    # ファイル名の sessionId も正本と照らす(本田さんだけの行のファイルは除く)
    if m and j.rows and not all(is_honda(r.get("executor") or "") for r in j.rows if r.get("executor")):
        if canonical is not None and m.group(3) != canonical:
            add(R_SESSION, f"ファイル名の sessionId {m.group(3)} が正本 seo-agent（{canonical}）と合わない")
    return j


# --------------------------------------------------------------------------
# 記録
# --------------------------------------------------------------------------
def next_intervention_number(path: Path) -> int:
    nums = [int(x) for x in re.findall(r"^[^#\n]*?,I-(\d+),", path.read_text(encoding="utf-8"), re.M)]
    return max(nums, default=0) + 1


def to_intervention(row: Dict[str, str], number: int) -> Dict[str, str]:
    """渡し用の行を interventions.csv の行にする(これまでの手作業の決まりと同じ)。"""
    scope = row["scope"].strip()
    note = (row.get("note") or "").strip()
    urls = URL_RE.findall(scope) if scope != NEW_ARTICLE_SCOPE else []
    if urls:
        scope = "site_content"
        note = f"対象：{'・'.join(urls)}。" + note
    if scope == NEW_ARTICLE_SCOPE and OVERLAP_PENDING not in note:
        note = (note.rstrip("。") + "。" if note else "") + OVERLAP_PENDING
    return {"date": row["date"].strip(), "intervention_id": f"I-{number}", "description": row["description"].strip(),
            "scope": scope, "executor": row["executor"].strip(), "touches_pool46": "no", "note": note}


def append_interventions(path: Path, rows: Sequence[Dict[str, str]]) -> None:
    text = path.read_text(encoding="utf-8")
    with open(path, "a", encoding="utf-8", newline="") as fh:
        if text and not text.endswith("\n"):
            fh.write("\n")
        w = csv.DictWriter(fh, fieldnames=INTERVENTION_FIELDS, lineterminator="\n")
        w.writerows(rows)


def load_processed(path: Path) -> set:
    if not path.exists():
        return set()
    with open(path, encoding="utf-8", newline="") as fh:
        return {r["handoff_id"] for r in csv.DictReader(fh)}


def append_processed(path: Path, entries: Sequence[Dict[str, str]]) -> None:
    new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=PROCESSED_FIELDS, lineterminator="\n")
        if new:
            w.writeheader()
        w.writerows(entries)


def copy_verified(src: Path, dest_dir: Path) -> Path:
    """元のファイルを写し、バイト単位で同じことを確かめる。違えば写しを消して止める。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / src.name
    if dest.exists() and dest.read_bytes() != src.read_bytes():
        raise RuntimeError(f"{dest} が既にあり、中身が違う")
    shutil.copyfile(src, dest)
    if hashlib.sha256(dest.read_bytes()).digest() != hashlib.sha256(src.read_bytes()).digest():
        dest.unlink()
        raise RuntimeError(f"{src.name} の写しがバイト単位で一致しない")
    return dest


def move_to_hold(src: Path, hold_dir: Path) -> Path:
    hold_dir.mkdir(parents=True, exist_ok=True)
    dest = hold_dir / src.name
    n = 1
    while dest.exists():
        dest = hold_dir / f"{src.stem}_{n}{src.suffix}"
        n += 1
    shutil.move(str(src), str(dest))
    return dest


def _append_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    with open(path, "a", encoding="utf-8", newline="") as fh:
        if old and not old.endswith("\n"):
            fh.write("\n")
        fh.write(text)


def diary_lines(now: dt.datetime, done: Sequence[Tuple[Judgement, List[Dict[str, str]]]]) -> str:
    out = [f"\n## {now:%Y-%m-%d}／seo-agent の渡し用の行の自動取り込み（src/handoff_ingest.py・{now:%H:%M} JST・自動記録）"]
    for j, recs in done:
        for src, rec in zip(j.rows, recs):
            out.append(f"- {j.path.name} の {src['handoff_id'].strip()} → {rec['intervention_id']}：{rec['description']}"
                       f"（scope={rec['scope']}・{rec['executor']}・touches_pool46=no・凍結46本へのリンク "
                       f"{src['links_to_pool46_before'].strip()}→{src['links_to_pool46_after'].strip()}）")
    return "\n".join(out) + "\n"


def _fence(text: str) -> str:
    return "~~~~\n" + text.rstrip("\n") + "\n~~~~"


def hold_report_text(now: dt.datetime, held: Sequence[Tuple[Path, str, List[Tuple[str, str]], str]],
                     pending: Sequence[Tuple[str, Dict[str, str]]] = ()) -> str:
    """効果測定チャットへそのまま貼れる文。held＝(元の名前の Path, 原文, 理由, 移した先), pending＝(ファイル名, 記録した行)。"""
    out = []
    for path, raw, reasons, where in held:
        kinds = list(dict.fromkeys(k for k, _ in reasons))
        what = "報告" if R_REPORT in kinds else "渡し用のファイル"
        out += [f"\n## {now:%Y-%m-%d %H:%M} JST／判断待ち：seo-agent の{what} {path.name}（自動取り込みで止めた）",
                "【効果測定チャットへ】seo-agent の" + what + "を自動取り込みで止めました。判断をお願いします。",
                "止めた理由：", *[f"- {REASON_TITLE[k]}" for k in kinds],
                *[f"  - {t}" for _, t in reasons if t], f"置き場所：{where}",
                ("報告の原文：" if R_REPORT in kinds else "該当行の原文："), _fence(raw)]
    for name, rec in pending:
        out += [f"\n## {now:%Y-%m-%d %H:%M} JST／確認待ち：新記事 {rec['intervention_id']}（{name}・記録は進めた）",
                "【効果測定チャットへ】新記事の行を interventions.csv に記録しました（note に「実験用プロンプトとの重なり：要確認」）。"
                "seo-agent の重なりの確認結果が届いたら note に追記します。",
                _fence(",".join(rec[c] for c in INTERVENTION_FIELDS))]
    return "\n".join(out) + "\n" if out else ""


def notify_slack(settings: Settings, text: str = SLACK_TEXT, log=print) -> bool:
    url = settings.slack or os.getenv("SLACK_WEBHOOK_URL", "").strip()
    if not url:
        log(f"[slack] 送り先が無いため送らない：{text}")
        return False
    try:
        req = urllib.request.Request(url, data=json.dumps({"text": text}).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15):
            pass
        return True
    except Exception as e:  # noqa: BLE001  知らせが届かなくても取り込みは止めない
        log(f"[slack] 送れなかった：{e!r}")
        return False


# --------------------------------------------------------------------------
# pytest と git
# --------------------------------------------------------------------------
def run_tests(repo: Path) -> Tuple[bool, str]:
    p = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"], cwd=repo,
                       capture_output=True, timeout=3600, creationflags=_no_window())
    out = p.stdout.decode("utf-8", "replace")
    return p.returncode == 0, "\n".join(out.strip().splitlines()[-15:])


def _git(repo: Path, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, creationflags=_no_window())


def git_sync(repo: Path) -> Tuple[bool, str]:
    """記録の前に最新にする。作業中の変更(本田さんの未 commit の変更)には触れない早送りだけ。"""
    if _git(repo, "fetch", "-q").returncode != 0:
        return False, "git fetch が失敗"
    p = _git(repo, "merge", "--ff-only", "-q", "@{u}")
    return p.returncode == 0, p.stderr.decode("utf-8", "replace").strip()


def git_commit_push(repo: Path, paths: Sequence[Path], message: str) -> Tuple[bool, str]:
    """触れたファイルだけを commit し、git pull --rebase してから push。衝突したら中止して止める。"""
    rel = [str(Path(p).resolve().relative_to(repo.resolve())).replace("\\", "/") for p in paths]
    for args in (["add", "--", *rel], ["commit", "-q", "-m", message, "--", *rel]):
        p = _git(repo, *args)
        if p.returncode != 0:
            return False, f"git {args[0]}：{p.stderr.decode('utf-8', 'replace').strip()}"
    p = _git(repo, "pull", "--rebase", "--autostash", "-q")
    if p.returncode != 0:
        _git(repo, "rebase", "--abort")
        return False, f"git pull --rebase が衝突した（中止した。commit は手元に残っている）：{p.stderr.decode('utf-8', 'replace').strip()}"
    p = _git(repo, "push", "-q")
    if p.returncode != 0:
        return False, f"git push：{p.stderr.decode('utf-8', 'replace').strip()}"
    return True, ""


# --------------------------------------------------------------------------
# 本体
# --------------------------------------------------------------------------
@dataclass
class Result:
    recorded: List[Tuple[str, List[str]]] = field(default_factory=list)  # (ファイル名, [I-xx])
    held: List[Tuple[str, List[str]]] = field(default_factory=list)      # (ファイル名, [理由の種類])
    skipped: List[str] = field(default_factory=list)                     # 処理済み
    committed: bool = False
    message: str = ""


def _where(path: Path, settings: Settings) -> str:
    try:
        return str(path.resolve().relative_to(settings.repo.resolve())).replace("\\", "/")
    except ValueError:
        return str(path)


def scan(settings: Settings) -> Tuple[List[Path], List[Path]]:
    """(渡し用のファイル 古い順, reports/ の報告)。"""
    if not settings.outbox.is_dir():
        return [], []
    files = sorted((p for p in settings.outbox.iterdir() if p.is_file() and p.suffix.lower() == ".csv"),
                   key=lambda p: (FILE_RE.match(p.name).group(1, 2) if FILE_RE.match(p.name) else ("", ""), p.name))
    rep_dir = settings.outbox / "reports"
    reports = sorted(p for p in rep_dir.iterdir() if p.is_file() and p.suffix.lower() == ".md") if rep_dir.is_dir() else []
    return files, reports


def run(settings: Settings, dry_run: bool = False, now: Optional[dt.datetime] = None,
        canonical: Optional[Callable[[Path], Optional[str]]] = None,
        tests: Callable[[Path], Tuple[bool, str]] = run_tests,
        sync: Optional[Callable[[Path], Tuple[bool, str]]] = git_sync,
        commit: Optional[Callable[[Path, Sequence[Path], str], Tuple[bool, str]]] = git_commit_push,
        slack: Callable[..., bool] = notify_slack, log=print) -> Result:
    now = now or dt.datetime.now(JST)
    res = Result()
    files, reports = scan(settings)
    if not settings.outbox.is_dir():
        log(f"[info] outbox が無い：{settings.outbox}")
    canon = (canonical or canonical_session)(settings.claude_md)
    processed = load_processed(settings.processed)
    judged: List[Judgement] = []
    for f in files:
        j = judge(f, canon)
        ids = [i.strip() for i in j.ids if i and i.strip()]
        if ids and all(i in processed for i in ids):
            res.skipped.append(f.name)
            continue
        if ids and any(i in processed for i in ids):
            j.reasons.append((R_FORMAT, "handoff_id の一部が処理済み："
                              + "・".join(i for i in ids if i in processed)))
        judged.append(j)

    if dry_run:
        log(f"[試し実行] outbox：{settings.outbox}（正本 seo-agent（{canon or '読めない'}））")
        log(f"  渡し用のファイル {len(files)}件（処理済み {len(res.skipped)}件）・reports/ の報告 {len(reports)}件")
        for j in judged:
            verdict = "自動で記録する" if j.ok else "止める（" + "・".join(dict.fromkeys(REASON_TITLE[k] for k, _ in j.reasons)) + "）"
            log(f"  - {j.path.name}：{len(j.rows)}行 → {verdict}")
            for _, t in j.reasons:
                log(f"      {t}")
        for r in reports:
            log(f"  - reports/{r.name} → 止める（{REASON_TITLE[R_REPORT]}）")
        res.recorded = [(j.path.name, []) for j in judged if j.ok]
        res.held = [(j.path.name, list(dict.fromkeys(k for k, _ in j.reasons))) for j in judged if not j.ok]
        res.held += [(f"reports/{r.name}", [R_REPORT]) for r in reports]
        return res

    ok = [j for j in judged if j.ok]
    held: List[Tuple[Path, str, List[Tuple[str, str]], str]] = []
    pending: List[Tuple[str, Dict[str, str]]] = []
    touched: List[Path] = []

    if ok and sync is not None:
        good, why = sync(settings.repo)
        if not good:
            log(f"[stop] 記録の前に最新にできない：{why}。今回は何も記録しない")
            res.message = why
            ok = []

    tests_failed = False
    if ok:
        backup = {p: (p.read_bytes() if p.exists() else None)
                  for p in (settings.interventions, settings.diary, settings.processed)}
        copies: List[Path] = []
        done: List[Tuple[Judgement, List[Dict[str, str]]]] = []
        try:
            number = next_intervention_number(settings.interventions)
            entries = []
            for j in ok:
                recs = []
                for r in j.rows:
                    rec = to_intervention(r, number)
                    number += 1
                    recs.append(rec)
                    if rec["scope"] == NEW_ARTICLE_SCOPE:
                        pending.append((j.path.name, rec))
                    entries.append({"handoff_id": r["handoff_id"].strip(), "file": j.path.name,
                                    "sha256": hashlib.sha256(j.raw).hexdigest(), "intervention_id": rec["intervention_id"],
                                    "processed_at": f"{now:%Y-%m-%d %H:%M:%S}"})
                append_interventions(settings.interventions, recs)
                copies.append(copy_verified(j.path, settings.handoff_dir))
                done.append((j, recs))
            append_processed(settings.processed, entries)
            _append_text(settings.diary, diary_lines(now, done))
            passed, tail = tests(settings.repo)
        except Exception as e:  # noqa: BLE001  途中で失敗したら元に戻して止める
            passed, tail = False, f"記録の途中で失敗：{e!r}"
        if not passed:
            for p, data in backup.items():
                if data is None:
                    p.unlink(missing_ok=True)
                else:
                    p.write_bytes(data)
            for c in copies:
                c.unlink(missing_ok=True)
            pending = []
            log(f"[stop] pytest が通らない（または記録に失敗）ため記録を元に戻した\n{tail}")
            for j in ok:
                where = move_to_hold(j.path, settings.hold_dir)
                touched.append(where)
                last = tail.strip().splitlines()[-1] if tail.strip() else ""
                held.append((j.path, j.raw.decode("utf-8-sig", "replace"), [(R_TESTS, f"pytest の最後の行：{last}")],
                             _where(where, settings)))
                res.held.append((j.path.name, [R_TESTS]))
            tests_failed = True
        else:
            touched += [settings.interventions, settings.diary, settings.processed, *copies]
            res.recorded = [(j.path.name, [r["intervention_id"] for r in recs]) for j, recs in done]

    for j in (j for j in judged if not j.ok):
        where = move_to_hold(j.path, settings.hold_dir)
        touched.append(where)
        held.append((j.path, j.raw.decode("utf-8-sig", "replace"), j.reasons,
                     _where(where, settings)))
        res.held.append((j.path.name, list(dict.fromkeys(k for k, _ in j.reasons))))
    for r in reports:
        raw = r.read_text(encoding="utf-8-sig", errors="replace")
        where = move_to_hold(r, settings.hold_dir / "reports")
        touched.append(where)
        held.append((r, raw, [(R_REPORT, "")],
                     _where(where, settings)))
        res.held.append((f"reports/{r.name}", [R_REPORT]))

    text = hold_report_text(now, held, pending)
    if text:
        _append_text(settings.hold_report, text)
        touched.append(settings.hold_report)

    if touched and commit is not None and not tests_failed:
        n_rec = sum(len(ids) for _, ids in res.recorded)
        msg = (f"data: seo-agent の渡し用の行を自動で取り込み（記録 {n_rec}行・止めた {len(res.held)}件）"
               "\n\nsrc/handoff_ingest.py による自動の commit")
        good, why = commit(settings.repo, touched, msg)
        res.committed = good
        if not good:
            log(f"[stop] {why}")
            _append_text(settings.hold_report, f"\n## {now:%Y-%m-%d %H:%M} JST／判断待ち：commit・push ができなかった\n"
                                               f"【効果測定チャットへ】{why}\n")
            held.append((settings.hold_report, "", [(R_GIT, why)], ""))
            res.message = why
    if held or pending:
        slack(settings, log=log)
    for name, ids in res.recorded:
        log(f"[ok] {name}：{', '.join(ids)} を記録")
    for name, kinds in res.held:
        log(f"[hold] {name}：{'・'.join(REASON_TITLE[k] for k in kinds)}")
    return res


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="何件あってどう判定されるかだけを出す（何も書かない）")
    a = ap.parse_args(argv)
    settings = load_settings()
    log_path = settings.handoff_dir / "ingest.log"
    settings.handoff_dir.mkdir(parents=True, exist_ok=True)

    def log(msg: str) -> None:
        print(msg)
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"{dt.datetime.now(JST):%Y-%m-%d %H:%M:%S} {msg}\n")

    try:
        acquire_lock(settings.lock, log=log)
    except IngestLocked as e:
        log(f"[skip] {e}")
        return 0
    try:
        run(settings, dry_run=a.dry_run, log=log)
    finally:
        release_lock(settings.lock)
    return 0


if __name__ == "__main__":
    sys.exit(main())
