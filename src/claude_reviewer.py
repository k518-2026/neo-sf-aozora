"""
Claude による校閲（ローカル LLM が書いた原稿を、公開前に直す）。

- 物語の筋・結末・文体は変えず、誤字・崩れた語・視点の混じり・繰り返し・
  実在機関の誤用・解説と参考文献の食い違いだけを直す。
- 冒頭（front matter と「原案」の行）と参考文献の節は Claude に渡すが、書き換えさせない。
  返ってきた本文・解説の部分だけを差し替えて組み立て直す。
- 校閲できなかった・不合格だった原稿は ReviewFailed を投げる。呼び出し側は
  content/ に置かず pending_review/ へ回すこと（黙って未校閲のまま公開しない）。

単体で試す:
    python -m src.claude_reviewer 原稿.md --out 校閲後.md
"""
import argparse
import json
import logging
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

import src.config  # noqa: F401  (.env を読み込む)

logger = logging.getLogger("claude-reviewer")

REVIEW_MODEL = os.getenv("CLAUDE_REVIEW_MODEL", "claude-opus-5-5")
REVIEW_EFFORT = os.getenv("CLAUDE_REVIEW_EFFORT", "high")

REF_HEADING = "### 【引用・参考文献"

SYSTEM_PROMPT = """あなたは日本語の小説の校閲者です。ローカルの小さな言語モデルが書いたSF短編を、公開前に校閲します。
作品は、青空文庫の古典を原案にして現代科学で語り直したもので、本文のあとに「作中技術のやさしい解説」が付いています。

# 守ること
- 書き直しではなく校閲です。あらすじ・結末・登場人物・場面の順序・語り口は変えません。
- 直す箇所は必要最小限にします。文章の好みで言い換えません。
- 原作（青空文庫の作品）について、確かでない事実（あらすじ・登場人物・刊行年など）を書き足しません。

# 直すもの
1. 誤字・脱字、文字化けや英字の混じった崩れた語（例:「マヨランナフェイrmionic」）、意味の通らない文。
2. 視点・人称・人物名の取り違え（同じ人物の名前が途中で変わる、一人称と三人称が混ざる など）。
3. 同じ文・同じ段落・同じ台詞の繰り返し。重複した方を削ります。
4. 実在の大学・研究所・企業・人物が、架空の研究や出来事の当事者として書かれている箇所。
   架空の名前か一般的な言い方（「ある大学の研究室」など）に置き換えます。
5. 解説の「現実の科学」の項で、参考文献や広く知られた事実と食い違う説明、根拠の無い数値、
   「最新の研究で〜が可能になった」のような誇張。確かな範囲まで弱めます。
   参考文献に無い研究を「実在する研究」として書かないでください。
6. 本文と解説の食い違い（本文に無い技術を解説が説明している など）。解説の側を本文に合わせます。

# 不合格（verdict = "reject"）にするとき
校閲で直しきれないときだけです。例: 本文が途中で切れている、大半が崩れていて読めない、
原作との関係がまったく無い、人を傷つける表現が物語の中心にある。

# 出力
- revised_text には、渡された【校閲する部分】を校閲した全文を、Markdown の書式（見出し・区切り・番号）を保って入れます。
  冒頭の front matter・「原案」の行・参考文献の節は含めません。
- issues には、直した箇所を1件ずつ入れます（original と fix は該当箇所の短い抜き出し）。
- 直す必要が無ければ verdict = "ok" とし、revised_text には元の文をそのまま入れます。
"""

OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["ok", "revised", "reject"]},
        "summary": {"type": "string"},
        "issues": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": [
                            "typo", "garbled", "pov", "repetition",
                            "real_institution", "science", "consistency", "other",
                        ],
                    },
                    "original": {"type": "string"},
                    "fix": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["category", "original", "fix", "reason"],
                "additionalProperties": False,
            },
        },
        "revised_text": {"type": "string"},
    },
    "required": ["verdict", "summary", "issues", "revised_text"],
    "additionalProperties": False,
}


class ReviewFailed(Exception):
    """校閲ができなかった、または不合格だった。原稿は公開に回さない。"""

    def __init__(self, message: str, report: Optional[dict] = None):
        super().__init__(message)
        self.report = report or {}


@dataclass
class ReviewResult:
    markdown: str
    verdict: str
    summary: str
    issues: List[dict] = field(default_factory=list)
    model: str = ""
    usage: dict = field(default_factory=dict)

    def to_report(self) -> dict:
        return {
            "verdict": self.verdict,
            "summary": self.summary,
            "issues": self.issues,
            "model": self.model,
            "usage": self.usage,
        }


def split_story(markdown: str):
    """(冒頭, 校閲する部分, 参考文献の節) に分ける。冒頭は「原案」の行まで。"""
    lines = markdown.splitlines(keepends=True)
    head_end = 0
    for i, line in enumerate(lines):
        if "原案" in line:
            head_end = i + 1
            break
    if head_end == 0:
        raise ReviewFailed("「原案」の行が見つからない（原稿の形式が想定と違う）")
    head = "".join(lines[:head_end])
    rest = "".join(lines[head_end:])
    idx = rest.find(REF_HEADING)
    if idx < 0:
        raise ReviewFailed("参考文献の節が見つからない（原稿の形式が想定と違う）")
    middle = rest[:idx]
    refs = rest[idx:]
    # 参考文献の直前の区切り線は参考文献側に残す
    m = re.search(r"\n-{3,}\s*\n\s*$", middle)
    if m:
        refs = middle[m.start():].lstrip("\n") + refs
        middle = middle[: m.start()] + "\n"
    return head, middle, refs


def _check_revised(original: str, revised: str):
    if not revised.strip():
        raise ReviewFailed("校閲結果の本文が空")
    ratio = len(revised) / max(len(original), 1)
    if not 0.6 <= ratio <= 1.3:
        raise ReviewFailed(f"校閲結果の長さが元の {ratio:.0%}（筋を変えた可能性がある）")
    if "（了）" in original and "（了）" not in revised:
        raise ReviewFailed("校閲結果に「（了）」が無い（本文が途中で切れた可能性がある）")
    if "【作中技術" in original and "【作中技術" not in revised:
        raise ReviewFailed("校閲結果に解説の見出しが無い")


def _work_label(work: Optional[dict]) -> str:
    if not work:
        return "（作品情報なし）"
    parts = [f"原作: {work.get('author', '?')}『{work.get('title', '?')}』"]
    if work.get("aozora_url"):
        parts.append(f"青空文庫: {work['aozora_url']}")
    return "\n".join(parts)


def review_story(markdown: str, work: Optional[dict] = None) -> ReviewResult:
    """原稿を校閲して ReviewResult を返す。できなければ ReviewFailed。"""
    try:
        import anthropic
    except ImportError as e:
        raise ReviewFailed("anthropic パッケージが入っていない（pip install anthropic）") from e

    if not (os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN")):
        raise ReviewFailed("ANTHROPIC_API_KEY が無い（.env に書く）")

    head, middle, refs = split_story(markdown)

    user_text = (
        f"{_work_label(work)}\n\n"
        "【冒頭（参考。書き換えない）】\n"
        f"{head}\n"
        "【参考文献（参考。書き換えない。解説の照合に使う）】\n"
        f"{refs}\n"
        "【校閲する部分】\n"
        f"{middle}"
    )

    client = anthropic.Anthropic()
    try:
        with client.beta.messages.stream(
            model=REVIEW_MODEL,
            max_tokens=32000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            thinking={"type": "adaptive"},
            output_config={
                "effort": REVIEW_EFFORT,
                "format": {"type": "json_schema", "schema": OUTPUT_SCHEMA},
            },
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_text}],
        ) as stream:
            message = stream.get_final_message()
    except anthropic.APIStatusError as e:
        raise ReviewFailed(f"Claude API エラー {e.status_code}: {e.message}") from e
    except anthropic.APIConnectionError as e:
        raise ReviewFailed(f"Claude API に接続できない: {e}") from e

    usage = {
        "input_tokens": getattr(message.usage, "input_tokens", None),
        "output_tokens": getattr(message.usage, "output_tokens", None),
    }
    if message.stop_reason == "refusal":
        raise ReviewFailed("Claude が校閲を断った（refusal）", {"usage": usage})
    if message.stop_reason == "max_tokens":
        raise ReviewFailed("校閲結果が途中で切れた（max_tokens）", {"usage": usage})

    text = next((b.text for b in message.content if b.type == "text"), "")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ReviewFailed(f"校閲結果を JSON として読めない: {e}", {"usage": usage}) from e

    report = {
        "verdict": data.get("verdict"),
        "summary": data.get("summary"),
        "issues": data.get("issues", []),
        "model": message.model,
        "usage": usage,
    }
    if data.get("verdict") == "reject":
        raise ReviewFailed(f"校閲で不合格: {data.get('summary')}", report)

    revised_middle = data.get("revised_text", "")
    _check_revised(middle, revised_middle)
    if not revised_middle.endswith("\n"):
        revised_middle += "\n"
    if not revised_middle.startswith("\n"):
        revised_middle = "\n" + revised_middle
    revised = head + revised_middle + "\n" + refs

    return ReviewResult(
        markdown=revised,
        verdict=data.get("verdict", ""),
        summary=data.get("summary", ""),
        issues=data.get("issues", []),
        model=message.model,
        usage=usage,
    )


def main():
    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    p = argparse.ArgumentParser(description="ローカル LLM の原稿を Claude で校閲する")
    p.add_argument("path", help="原稿の Markdown")
    p.add_argument("--out", help="校閲後の Markdown の保存先（省略時は表示だけ）")
    p.add_argument("--report", help="校閲の記録（JSON）の保存先")
    args = p.parse_args()

    src_text = Path(args.path).read_text(encoding="utf-8")
    try:
        result = review_story(src_text)
    except ReviewFailed as e:
        print(f"校閲できなかった: {e}")
        if args.report and e.report:
            Path(args.report).write_text(json.dumps(e.report, ensure_ascii=False, indent=2), encoding="utf-8")
        sys.exit(2)

    if args.out:
        Path(args.out).write_text(result.markdown, encoding="utf-8")
    if args.report:
        Path(args.report).write_text(json.dumps(result.to_report(), ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"判定: {result.verdict} / 修正 {len(result.issues)} 件 / {result.model} / {result.usage}")
    print(result.summary)
    for it in result.issues:
        print(f"- [{it['category']}] {it['original']} → {it['fix']}（{it['reason']}）")


if __name__ == "__main__":
    main()
