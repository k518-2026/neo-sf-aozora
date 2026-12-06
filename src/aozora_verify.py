"""青空文庫の公式作品一覧（list_person_all_extended_utf8.zip）で、題材が実在するかを確かめる。

ローカル LLM が存在しない作品名をでっち上げたことがあるため（2026-12-04）、
題材の自動生成を許可するときは、必ずこの照合を通す。
著作権が消えている作品（作品著作権フラグ = なし）だけを通す。
"""
import csv
import io
import logging
import os
import tempfile
import time
import unicodedata
import urllib.request
import zipfile
from typing import Dict, List, Optional

logger = logging.getLogger("aozora-verify")

INDEX_URL = "https://www.aozora.gr.jp/index_pages/list_person_all_extended_utf8.zip"
CACHE_PATH = os.getenv("AOZORA_INDEX_CACHE", os.path.join(tempfile.gettempdir(), "aozora_index.zip"))
_rows: Optional[List[Dict[str, str]]] = None


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    for ch in " 　『』「」（）()・、。":
        s = s.replace(ch, "")
    return s


def _load() -> List[Dict[str, str]]:
    global _rows
    if _rows is not None:
        return _rows
    if not os.path.exists(CACHE_PATH) or time.time() - os.path.getmtime(CACHE_PATH) > 30 * 86400:
        logger.info("青空文庫の作品一覧を取得します: %s", INDEX_URL)
        req = urllib.request.Request(INDEX_URL, headers={"User-Agent": "neo-sf-aozora/1.0"})
        with urllib.request.urlopen(req, timeout=90) as res, open(CACHE_PATH, "wb") as f:
            f.write(res.read())
    with zipfile.ZipFile(CACHE_PATH) as z:
        name = z.namelist()[0]
        with io.TextIOWrapper(z.open(name), encoding="utf-8-sig") as t:
            _rows = list(csv.DictReader(t))
    logger.info("青空文庫の作品一覧: %d 行", len(_rows))
    return _rows


def find_work(title: str, author: str) -> Optional[Dict[str, str]]:
    """題名と著者が一覧に実在し、著作権が消えていれば、その行を返す。なければ None。"""
    t = _norm(title)
    a = _norm(author)
    if not t or not a:
        return None
    for r in _load():
        if r.get("作品著作権フラグ") != "なし":
            continue
        if _norm(r.get("姓", "") + r.get("名", "")) != a:
            continue
        if _norm(r.get("作品名", "")) == t or (_norm(r.get("作品名", "")) + _norm(r.get("副題", ""))) == t:
            return r
    return None


def sample_candidates(authors: List[str], exclude_titles: set, n: int = 8) -> List[Dict[str, str]]:
    """指定の著者の小説（NDC 913）で、著作権が消え、新字新仮名で、まだ使っていない実在作品をランダムに返す。"""
    import random
    want = {_norm(a) for a in authors}
    ex = {_norm(t) for t in exclude_titles}
    seen = set()
    pool = []
    for r in _load():
        if r.get("作品著作権フラグ") != "なし" or r.get("分類番号") != "NDC 913" or r.get("文字遣い種別") != "新字新仮名":
            continue
        if _norm(r.get("姓", "") + r.get("名", "")) not in want:
            continue
        key = _norm(r.get("作品名", ""))
        if key in ex or key in seen:
            continue
        seen.add(key)
        pool.append(r)
    random.shuffle(pool)
    return pool[:n]
