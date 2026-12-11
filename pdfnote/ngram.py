"""日本語対応の全文検索トークナイザ。

FTS5 の trigram トークナイザは3文字未満のクエリを引けない（「設定」が0件になる）。
そこで CJK はバイグラムに自前展開して unicode61 で索引し、
検索時は「FTS5で候補を絞る → 正規化した原文で部分一致検証」の2段構えにする。

この設計の要点は **FTS5 は候補を狭めるだけの装置** だということ。
正しさは最後の部分一致検証が担保する。だから索引側で表現できない条件は
「AND から項を落とす」= 候補を広げる方向に倒せば、取りこぼしは出ない。

検索の意味論:
  - CJK は部分一致（「設定」が「価格設定や」にヒットする）
  - ASCII は語の前方一致（「install」が「Installation」にヒットする。
    ただし「ai」は「openai」にヒットしない ＝ 語中一致はしない）
  - 1文字のCJKクエリだけは索引に載らないため全走査にフォールバックする
"""

from __future__ import annotations

import re
import unicodedata

# ひらがな・カタカナ・CJK統合漢字（拡張A含む）・互換漢字・半角カナ
_CJK_CLASS = r"぀-ヿ㐀-䶿一-鿿豈-﫿ｦ-ﾟ"
_CJK_RUN = re.compile(f"^[{_CJK_CLASS}]+$")
# 英字と数字は別トークンにする。でないと "ROI" が "ROI73" を引けない。
_TOKEN = re.compile(f"[{_CJK_CLASS}]+|[A-Za-z]+|[0-9]+")

N = 2

# トークンの切り方を変えたら必ず上げること。
# 古い索引のまま新しいクエリを投げると、当たるはずのものが静かに0件になる。
#   1: 最初の版（英数を [A-Za-z0-9_]+ でひとまとめ）
#   2: 英字と数字を分離、ASCII は前方一致
TOKENIZER_VERSION = 2


def normalize(text: str) -> str:
    """索引と検索で共通に使う正規化。全角英数→半角、半角カナ→全角、大小文字を潰す。"""
    return unicodedata.normalize("NFKC", text).casefold()


def _escape(gram: str) -> str:
    """FTS5 の演算子として解釈されないよう二重引用符で包む。"""
    return '"{}"'.format(gram.replace('"', '""'))


def ngramize(text: str, n: int = N) -> str:
    """索引用の文字列へ変換する。

    CJK の連続は重なりバイグラムへ、ASCII 語・数字はそのまま1トークンで残す。
    記号・空白は検索キーにならないので捨てる。
    """
    out: list[str] = []
    for token in _TOKEN.findall(normalize(text)):
        if _CJK_RUN.match(token):
            if len(token) < n:
                out.append(token)
            else:
                out.extend(token[i : i + n] for i in range(len(token) - n + 1))
        else:
            out.append(token)
    return " ".join(out)


def match_expression(query: str, n: int = N) -> str | None:
    """クエリを FTS5 の MATCH 式へ変換する。

    索引で表現できない項（1文字のCJK）は落とす。落とすと候補が広がるだけで
    取りこぼしにはならない。全項が落ちたら None を返し、呼び出し側は全走査する。
    """
    terms: list[str] = []
    for token in _TOKEN.findall(normalize(query)):
        if _CJK_RUN.match(token):
            if len(token) < n:
                continue  # 1文字は索引に載らない -> 項ごと落とす
            terms.extend(_escape(token[i : i + n]) for i in range(len(token) - n + 1))
        else:
            # ASCII は前方一致。"install" で "installation" を拾うため。
            terms.append(_escape(token) + "*")
    if not terms:
        return None
    return " AND ".join(terms)


def query_terms(query: str) -> list[str]:
    """クエリを索引と同じ単位に割る。

    空白だけでなく CJK と ASCII の境目でも割れる（`三連複BOX6` →
    `三連複` と `box6`）。索引側の ngramize がまさにこの単位でトークンを
    作って AND しているので、検証も同じ単位にしないと辻褄が合わない。
    """
    return _TOKEN.findall(normalize(query))


def contains(haystack: str, needle: str) -> bool:
    """偽陽性を落とすための最終検証。

    **語ごとに見ること。** クエリ全体が丸ごと部分一致することを要求すると、
    「三連複BOX6 的中率」のような複数語のクエリが必ず0件になる。
    単語で引く人間には気づけないが、自然文を投げてくるLLMには致命的だった。
    """
    normalized = normalize(haystack)
    terms = query_terms(needle)
    if not terms:
        return False
    return all(term in normalized for term in terms)
