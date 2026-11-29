"""フェーズ0：答えのチャンクが上位何位に来るかを測る。

質問ごとに、次の3通りで Retrieve を1回ずつ呼ぶ（いずれも 自部門 + general で絞り込み）。
  semantic : リランクなし（CANDIDATES 件）
  amazon   : CANDIDATES 件を取って Amazon Rerank 1.0 で並べ替え
  cohere   : CANDIDATES 件を取って Cohere Rerank 3.5 で並べ替え

「答えのチャンク」= expect_source を含む文書 かつ 本文が expect_regex に一致する最初のチャンク。
集計：Hit@5 / Hit@10 / Hit@CANDIDATES / MRR。expect_source がない質問（答えがない質問）は
1位のスコアだけ記録する（後で [NO_ANSWER] やキャッシュのしきい値を決める材料）。

使い方: python search_eval.py <questions.json> <results.json>
"""

import json
import os
import re
import sys
import time

import boto3
from botocore.exceptions import BotoCoreError, ClientError

REGION = os.environ["AWS_REGION"]
KB_ID = os.environ["KB_ID"]
CANDIDATES = int(os.environ.get("CANDIDATES", "20"))
SHOW_SNIPPETS = os.environ.get("SHOW_SNIPPETS", "true").lower() == "true"
RERANK_MODELS = [m.strip() for m in os.environ["RERANK_MODELS"].split(",") if m.strip()]
DEPT_RE = re.compile(r"^[a-z0-9_-]+$")

client = boto3.client("bedrock-agent-runtime", region_name=REGION)


def dept_filter(dept: str) -> dict:
    """自部門 + general。規則外の部門は general に丸める（Query Lambda と同じ規則）。"""
    dept = dept if DEPT_RE.match(dept or "") else "general"
    depts = sorted({dept, "general"})
    if len(depts) == 1:
        return {"equals": {"key": "department", "value": "general"}}
    return {"orAll": [{"equals": {"key": "department", "value": d}} for d in depts]}


def source_key(result: dict) -> str:
    """出典は location.s3Location.uri を優先（Ingestion編 #4）。s3://bucket/key → key"""
    uri = (result.get("location", {}).get("s3Location", {}) or {}).get("uri") or result.get(
        "metadata", {}
    ).get("x-amz-bedrock-kb-source-uri", "")
    return uri.split("/", 3)[3] if uri.startswith("s3://") and uri.count("/") >= 3 else uri


def retrieve(question: str, dept: str, rerank_model: str | None) -> tuple[list[dict], float]:
    vsc: dict = {"numberOfResults": CANDIDATES, "filter": dept_filter(dept)}
    if rerank_model:
        vsc["rerankingConfiguration"] = {
            "type": "BEDROCK_RERANKING_MODEL",
            "bedrockRerankingConfiguration": {
                # 候補を全部並べ替えて返してもらい、順位を測る
                # ※ Rerank API は numberOfResults、Retrieve の中では numberOfRerankedResults
                "numberOfRerankedResults": CANDIDATES,
                "modelConfiguration": {
                    "modelArn": f"arn:aws:bedrock:{REGION}::foundation-model/{rerank_model}"
                },
            },
        }
    t0 = time.perf_counter()
    resp = client.retrieve(
        knowledgeBaseId=KB_ID,
        retrievalQuery={"text": question},
        retrievalConfiguration={"vectorSearchConfiguration": vsc},
    )
    elapsed = time.perf_counter() - t0
    hits = [
        {
            "rank": i + 1,
            "source": source_key(r),
            "department": r.get("metadata", {}).get("department"),
            "score": r.get("score"),
            "text": r.get("content", {}).get("text", ""),
        }
        for i, r in enumerate(resp.get("retrievalResults", []))
    ]
    return hits, elapsed


def answer_rank(hits: list[dict], q: dict) -> tuple[int | None, str | None]:
    """答えのチャンクの順位と、正規表現に一致した箇所の前後（判定が正しいか目で確認するため）"""
    src = q.get("expect_source")
    if not src:
        return None, None
    pattern = re.compile(q.get("expect_regex", "."), re.IGNORECASE)
    for h in hits:
        if src not in h["source"]:
            continue
        m = pattern.search(h["text"])
        if m:
            ctx = h["text"][max(0, m.start() - 80) : m.end() + 80]
            return h["rank"], re.sub(r"\s+", " ", ctx)
    return None, None


def fmt_score(s) -> str:
    return f"{s:.3f}" if isinstance(s, (int, float)) else "-"


def main() -> None:
    questions = json.load(open(sys.argv[1], encoding="utf-8"))["questions"]
    results_path = sys.argv[2]

    configs: list[tuple[str, str | None]] = [("semantic", None)]
    for m in RERANK_MODELS:
        configs.append((m.split(".")[0], m))  # amazon / cohere

    records = []
    errors = 0
    for q in questions:
        for name, model in configs:
            rec = {"id": q["id"], "question": q["question"], "department": q["department"], "config": name}
            try:
                hits, elapsed = retrieve(q["question"], q["department"], model)
                rank, match_ctx = answer_rank(hits, q)
                rec.update(
                    {
                        "rank": rank,
                        "match_context": match_ctx,
                        "answer_score": hits[rank - 1]["score"] if rank else None,
                        "top1_source": hits[0]["source"] if hits else None,
                        "top1_score": hits[0]["score"] if hits else None,
                        "n_hits": len(hits),
                        "departments": sorted({h["department"] or "?" for h in hits}),
                        "latency": round(elapsed, 2),
                        "hits": [{k: v for k, v in h.items() if k != "text"} | {"text": h["text"][:300]} for h in hits],
                    }
                )
            except ClientError as e:
                errors += 1
                err = e.response.get("Error", {})
                rec["error"] = f"{err.get('Code')}: {err.get('Message')}"[:300]
            except BotoCoreError as e:  # ParamValidationError など（送信前のエラー）
                errors += 1
                rec["error"] = f"{type(e).__name__}: {e}"[:300].replace("\n", " ")
            records.append(rec)
            print(json.dumps({k: v for k, v in rec.items() if k != "hits"}, ensure_ascii=False))

    json.dump(records, open(results_path, "w", encoding="utf-8"), ensure_ascii=False, indent=2)

    # ---- Summary ----
    L: list[str] = []
    L.append(f"## 検索評価（候補 {CANDIDATES} 件、自部門 + general で絞り込み）")
    L.append("")
    L.append("### 集計（答えがある質問のみ）")
    L.append("")
    L.append(f"| 方式 | Hit@5 | Hit@10 | Hit@{CANDIDATES} | MRR | 平均時間 |")
    L.append("|---|---|---|---|---|---|")
    for name, _ in configs:
        rs = [r for r in records if r["config"] == name and "error" not in r]
        scored = [r for r in rs if next(q for q in questions if q["id"] == r["id"]).get("expect_source")]
        n = len(scored)
        if n == 0:
            L.append(f"| {name} | - | - | - | - | - |")
            continue
        h5 = sum(1 for r in scored if r["rank"] and r["rank"] <= 5)
        h10 = sum(1 for r in scored if r["rank"] and r["rank"] <= 10)
        hall = sum(1 for r in scored if r["rank"])
        mrr = sum(1 / r["rank"] for r in scored if r["rank"]) / n
        lat = sum(r["latency"] for r in rs) / len(rs)
        L.append(f"| {name} | {h5}/{n} | {h10}/{n} | {hall}/{n} | {mrr:.2f} | {lat:.2f}秒 |")
    L.append("")
    L.append("### 質問ごと")
    L.append("")
    L.append("| 質問 | 部門 | 方式 | 答えの順位 | 答えのスコア | 1位の文書 | 1位のスコア | 件数 | 出てきた部門 |")
    L.append("|---|---|---|---|---|---|---|---|---|")
    for r in records:
        if "error" in r:
            L.append(f"| {r['question']} | {r['department']} | {r['config']} | ❌ {r['error']} | | | | | |")
            continue
        has_expect = next(q for q in questions if q["id"] == r["id"]).get("expect_source")
        rank_txt = (str(r["rank"]) if r["rank"] else "圏外") if has_expect else "（答えなし）"
        L.append(
            f"| {r['question']} | {r['department']} | {r['config']} | {rank_txt} | {fmt_score(r['answer_score'])} | "
            f"{r['top1_source']} | {fmt_score(r['top1_score'])} | {r['n_hits']} | {', '.join(r['departments'])} |"
        )
    L.append("")
    L.append("> スコアは方式ごとに尺度が違う（semantic = 類似度、amazon / cohere = 関連度）。方式をまたいで値を比べない。")

    L.append("")
    L.append("### 判定の根拠（答えと判定したチャンクの、一致した箇所の前後）")
    L.append("")
    L.append("| 質問 | 方式 | 順位 | 一致した箇所 |")
    L.append("|---|---|---|---|")
    for r in records:
        if r.get("match_context"):
            ctx = r["match_context"].replace("|", "\\|")
            L.append(f"| {r['question']} | {r['config']} | {r['rank']} | …{ctx}… |")

    if SHOW_SNIPPETS:
        L.append("")
        L.append("### 上位5チャンクの冒頭（semantic）— expect_regex の調整用")
        for r in records:
            if r["config"] != "semantic" or "error" in r:
                continue
            L.append("")
            L.append(f"<details><summary>{r['question']}（{r['department']}）</summary>")
            L.append("")
            for h in r["hits"][:5]:
                snippet = re.sub(r"\s+", " ", h["text"])[:120].replace("|", "\\|")
                L.append(f"{h['rank']}. `{h['source']}` ({fmt_score(h['score'])}) {snippet}")
            L.append("")
            L.append("</details>")

    text = "\n".join(L) + "\n"
    print(text)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(text)

    if errors:
        print(f"::error::Retrieve の失敗が {errors} 件あります")
        sys.exit(1)


if __name__ == "__main__":
    main()