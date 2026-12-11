"""マスコット側から pdfnote を使うための最小実装。

やっていることは3つだけ:
  1. pdfnote の /tools から道具の定義を貰う
  2. それを Ollama の chat に tools= として渡す
  3. モデルが道具を呼んだら pdfnote に中継し、結果を返してもう一度考えさせる

依存は requests だけ。ollama パッケージは要らない（HTTP を直接叩く）。

**モデルの大きさに注意。** qwen3.6 は 22GB あり、num_ctx を広げると
KVキャッシュで物理メモリを食い潰す。ここでは既定を llama3.2 にし、
num_ctx も 4096 に抑えてある。大きいモデルを使うときは num_ctx を上げないこと。

    python examples/mascot_client.py "競馬の資料から三連複の的中率を調べて"
"""

from __future__ import annotations

import json
import sys

import requests

PDFNOTE = "http://127.0.0.1:8765"
OLLAMA = "http://127.0.0.1:11434"
# llama3.2(1.9GB) でも道具は呼べるが日本語が壊れ、検索語が意味不明になった。
# qwen14b-mid(8.4GB) なら実用になり、32GB RAM でも余裕がある。
MODEL = "qwen14b-mid:latest"
# qwen3.6(22GB) を使う場合もここは広げないこと。
# num_ctx を上げるとKVキャッシュが膨らみ、本体と合わせて物理メモリを超える。
NUM_CTX = 4096

SYSTEM = (
    "あなたはユーザーのPDF本棚を手伝う相棒です。"
    "本棚について聞かれたら必ず search_library で調べてから答えます。"
    "答えるときは出典（citation）を必ず添えてください。"
    "推測で埋めず、見つからなければ見つからないと言ってください。"
)


def call_tool(name: str, args: dict) -> dict:
    """モデルが呼んだ道具を pdfnote のAPIへ中継する。"""
    try:
        if name == "search_library":
            return requests.get(f"{PDFNOTE}/search", timeout=15, params={
                "q": args.get("query", ""),
                "tag": args.get("tag"),
                "limit": args.get("limit", 5),
            }).json()
        if name == "get_my_notes":
            params = {"doc_id": args["doc_id"]} if args.get("doc_id") else {}
            return requests.get(f"{PDFNOTE}/notes", params=params, timeout=15).json()
        if name == "now_reading":
            return requests.get(f"{PDFNOTE}/reading", timeout=15).json()
        if name == "open_at":
            return requests.post(f"{PDFNOTE}/open", timeout=15, json={
                "doc_id": args["doc_id"], "page": args.get("page", 1),
            }).json()
        return {"error": f"知らない道具です: {name}"}
    except requests.RequestException as exc:
        return {"error": f"pdfnote に繋がりません: {exc}"}


def ask(question: str, model: str = MODEL, max_rounds: int = 4) -> str:
    tools = requests.get(f"{PDFNOTE}/tools", timeout=10).json()["tools"]
    messages = [
        {"role": "system", "content": SYSTEM},
        {"role": "user", "content": question},
    ]

    for _ in range(max_rounds):
        reply = requests.post(f"{OLLAMA}/api/chat", timeout=180, json={
            "model": model,
            "messages": messages,
            "tools": tools,
            "stream": False,
            "options": {"num_ctx": NUM_CTX},
        }).json()["message"]
        messages.append(reply)

        calls = reply.get("tool_calls")
        if not calls:
            return reply.get("content", "")

        for call in calls:
            name = call["function"]["name"]
            args = call["function"]["arguments"]
            if isinstance(args, str):
                args = json.loads(args)
            print(f"  [道具] {name}({args})")
            result = call_tool(name, args)
            messages.append({
                "role": "tool",
                "content": json.dumps(result, ensure_ascii=False)[:4000],
            })

    return "（道具を呼び続けて答えに辿り着けませんでした）"


if __name__ == "__main__":
    question = " ".join(sys.argv[1:]) or "いま何を読んでいましたか？"
    print(f"Q: {question}\n")
    print(ask(question))
