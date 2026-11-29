"""フェーズ0：回答モデルとリランカーの疎通確認。

- jp. の Anthropic 推論プロファイルを一覧（実際の ID と振り先リージョンを確認）
- CHAT_MODELS を Converse で1回ずつ呼ぶ（呼べる = 一覧に出る、ではないため）
- RERANK_MODELS を Rerank API で呼び、日本語の質問で英語の正解文書が1位になるか確認

結果は GITHUB_STEP_SUMMARY に表で出す。1つでも失敗したら exit 1。
"""

import os
import sys
import time

import boto3
from botocore.exceptions import ClientError

REGION = os.environ["AWS_REGION"]
CHAT_MODELS = [m.strip() for m in os.environ["CHAT_MODELS"].split(",") if m.strip()]
RERANK_MODELS = [m.strip() for m in os.environ["RERANK_MODELS"].split(",") if m.strip()]

bedrock = boto3.client("bedrock", region_name=REGION)
runtime = boto3.client("bedrock-runtime", region_name=REGION)
agent_runtime = boto3.client("bedrock-agent-runtime", region_name=REGION)

lines: list[str] = []
failed = False


def out(line: str = "") -> None:
    print(line)
    lines.append(line)


def err_text(e: Exception) -> str:
    if isinstance(e, ClientError):
        code = e.response.get("Error", {}).get("Code", "")
        msg = e.response.get("Error", {}).get("Message", "")
        return f"{code}: {msg}"[:300]
    return f"{type(e).__name__}: {e}"[:300]


# 1. jp. の Anthropic 推論プロファイル一覧
out("## 1. jp. の Anthropic 推論プロファイル")
out()
out("| inferenceProfileId | 振り先リージョン |")
out("|---|---|")
try:
    paginator = bedrock.get_paginator("list_inference_profiles")
    rows = []
    for page in paginator.paginate(typeEquals="SYSTEM_DEFINED"):
        for p in page.get("inferenceProfileSummaries", []):
            pid = p["inferenceProfileId"]
            if pid.startswith("jp.") and "anthropic" in pid:
                regions = sorted({m["modelArn"].split(":")[3] for m in p.get("models", [])})
                rows.append((pid, ", ".join(regions)))
    for pid, regions in sorted(rows):
        out(f"| `{pid}` | {regions} |")
    if not rows:
        out("| （見つかりません） | |")
except Exception as e:  # noqa: BLE001
    out(f"| 一覧の取得に失敗 | {err_text(e)} |")
out()

# 2. 回答モデルの疎通確認
out("## 2. 回答モデル（Converse）")
out()
out("| モデル | 結果 | 応答 | 入力 / 出力トークン | 時間 |")
out("|---|---|---|---|---|")
for model_id in CHAT_MODELS:
    try:
        t0 = time.perf_counter()
        resp = runtime.converse(
            modelId=model_id,
            messages=[{"role": "user", "content": [{"text": "「OK」とだけ返してください。"}]}],
            inferenceConfig={"maxTokens": 1000},
        )
        elapsed = time.perf_counter() - t0
        blocks = resp["output"]["message"]["content"]
        # 推論（reasoningContent）ブロックが入るモデルもあるので text だけ拾う
        text = "".join(b.get("text", "") for b in blocks).strip().replace("\n", " ")
        usage = resp.get("usage", {})
        ok = bool(text)
        failed |= not ok
        out(
            f"| `{model_id}` | {'✅' if ok else '❌ 空応答'} | {text[:40]} | "
            f"{usage.get('inputTokens', '-')} / {usage.get('outputTokens', '-')} | {elapsed:.1f}秒 |"
        )
    except Exception as e:  # noqa: BLE001
        failed = True
        out(f"| `{model_id}` | ❌ | {err_text(e)} | - | - |")
out()

# 3. リランカーの疎通確認（日本語の質問 × 英語の文書）
out("## 3. リランカー（Rerank API）")
out()
out("質問「有給休暇は年に何日もらえますか？」に対し、0番（正解の英語文）が1位になれば ✅")
out()
out("| モデル | 結果 | 1位 | スコア（0番 / 1番 / 2番） | 時間 |")
out("|---|---|---|---|---|")
docs = [
    "Employees are entitled to 15 days of privilege leave per calendar year.",
    "Meeting rooms can be booked for a maximum of 3 hours at a time.",
    "To connect to the office Wi-Fi, select the SSID and enter the password.",
]
for model in RERANK_MODELS:
    arn = f"arn:aws:bedrock:{REGION}::foundation-model/{model}"
    try:
        t0 = time.perf_counter()
        resp = agent_runtime.rerank(
            queries=[{"type": "TEXT", "textQuery": {"text": "有給休暇は年に何日もらえますか？"}}],
            sources=[
                {"type": "INLINE", "inlineDocumentSource": {"type": "TEXT", "textDocument": {"text": d}}}
                for d in docs
            ],
            rerankingConfiguration={
                "type": "BEDROCK_RERANKING_MODEL",
                "bedrockRerankingConfiguration": {
                    "numberOfResults": len(docs),
                    "modelConfiguration": {"modelArn": arn},
                },
            },
        )
        elapsed = time.perf_counter() - t0
        results = resp["results"]
        scores = {r["index"]: r["relevanceScore"] for r in results}
        top = results[0]["index"]
        ok = top == 0
        failed |= not ok
        score_txt = " / ".join(f"{scores.get(i, 0):.3f}" for i in range(len(docs)))
        out(f"| `{model}` | {'✅' if ok else '⚠️ 順位が想定外'} | {top}番 | {score_txt} | {elapsed:.1f}秒 |")
    except Exception as e:  # noqa: BLE001
        failed = True
        out(f"| `{model}` | ❌ | {err_text(e)} | - | - |")
out()

summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
if summary_path:
    with open(summary_path, "a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

if failed:
    print("::error::失敗した項目があります。Summary の ❌ を確認してください")
    sys.exit(1)