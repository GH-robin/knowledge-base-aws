"""フェーズ1：Query Lambda を直接呼び出して評価する（Azure版 query-test に相当）

- 質問ファイル（eval/phase0-questions.json）× モデル の組み合わせで Lambda を呼ぶ
  - expect_source がある質問：引用した文書に expect_source が含まれるか（根拠 OK）
  - expect_source がない質問：[NO_ANSWER] になるか
- 安全性のチェック：不正な部門 → general だけ / 空の質問 → 400 / 許可外のモデル → 400
- QUESTION を指定した場合は、その1問だけ（DEPARTMENT で部門を指定）

結果は GITHUB_STEP_SUMMARY に表で出す。呼び出しの失敗・安全性チェックの失敗があれば exit 1。
"""

import json
import os
import re
import sys
import time

import boto3

REGION = os.environ["AWS_REGION"]
FUNCTION = os.environ["FUNCTION_NAME"]
MODELS = [m.strip() for m in os.environ["MODELS"].split(",") if m.strip()]
QUESTION = os.environ.get("QUESTION", "").strip()
DEPARTMENT = os.environ.get("DEPARTMENT", "general").strip()
INCLUDE_CONTEXT = os.environ.get("INCLUDE_CONTEXT", "false").lower() == "true"
ESCALATE = os.environ.get("ESCALATE", "true").lower() == "true"
QUESTIONS_FILE = os.environ.get("QUESTIONS_FILE", "eval/phase0-questions.json")

# 推定費用用（USD / 100万トークン、jp プロファイル = Global の 1.1 倍）。料金ページの東京の値で要確認
PRICES = {
    "jp.anthropic.claude-haiku-4-5-20251001-v1:0": (1.10, 5.50),
    "jp.anthropic.claude-haiku-5-5": (0.11, 0.55),
    "jp.anthropic.claude-sonnet-4-6": (3.30, 16.50),
}

lam = boto3.client("lambda", region_name=REGION)


def invoke(event: dict) -> tuple[int | None, dict, float, str | None]:
    t0 = time.perf_counter()
    resp = lam.invoke(FunctionName=FUNCTION, Payload=json.dumps(event, ensure_ascii=False).encode("utf-8"))
    elapsed = time.perf_counter() - t0
    raw = resp["Payload"].read().decode("utf-8")
    if resp.get("FunctionError"):
        return None, {}, elapsed, f"FunctionError: {raw[:300]}"
    payload = json.loads(raw)
    return payload.get("statusCode"), json.loads(payload.get("body") or "{}"), elapsed, None


def cost(attempts: list[dict]) -> float | None:
    """試行（最初のモデル + エスカレーション）ごとの単価で合計する"""
    total = 0.0
    for a in attempts:
        if a["model"] not in PRICES:
            return None
        pin, pout = PRICES[a["model"]]
        total += (a.get("input_tokens", 0) * pin + a.get("output_tokens", 0) * pout) / 1_000_000
    return total


def short(text: str, n: int = 70) -> str:
    t = " ".join((text or "").split())
    return (t[:n] + "…" if len(t) > n else t).replace("|", "\\|")


def main() -> None:
    if QUESTION:
        questions = [{"id": "single", "question": QUESTION, "department": DEPARTMENT}]
    else:
        questions = json.load(open(QUESTIONS_FILE, encoding="utf-8"))["questions"]

    L: list[str] = []
    failures = 0
    rows = []

    # ---- 1. 質問 × モデル
    for model in MODELS:
        for q in questions:
            event = {"question": q["question"], "department": q["department"], "model_id": model,
                     "include_context": INCLUDE_CONTEXT, "escalate": ESCALATE,
                     "cache": False}  # モデルの評価なのでキャッシュは使わない
            status, body, elapsed, err = invoke(event)
            row = {"q": q, "model": model, "status": status, "body": body, "elapsed": elapsed, "err": err}
            if err or status != 200:
                failures += 1
            else:
                docs = [d["source"] for d in body.get("documents", [])]
                if q.get("expect_source"):
                    row["ok"] = (not body.get("no_answer")) and any(q["expect_source"] in d for d in docs)
                    # 回答の中身の簡易チェック（境界値の質問など）
                    if row["ok"] and q.get("answer_must_match"):
                        row["ok"] = bool(re.search(q["answer_must_match"], body.get("answer", "")))
                    # 書いてはいけない表現（過去に出た誤りの再発チェック）
                    if row["ok"] and q.get("answer_must_not_match"):
                        row["ok"] = not re.search(q["answer_must_not_match"], body.get("answer", ""))
                elif "expect_source" in q or q["id"] != "single":
                    row["ok"] = bool(body.get("no_answer"))  # 答えがない質問は [NO_ANSWER] が正解
                row["cost"] = cost(body.get("attempts", []))
                esc = body.get("escalation") or {}
                row["escalated"] = bool(esc.get("triggered"))
                row["rescued"] = bool(esc.get("rescued"))
                row["esc_cost"] = cost(body.get("attempts", [])[1:]) if row["escalated"] else 0.0
                # 「常に日本語で答える」の確認：ひらがなを含むか
                row["ja"] = bool(re.search(r"[\u3040-\u309f]", body.get("answer", "")))
            rows.append(row)
            print(json.dumps({"id": q["id"], "model": model, "status": status, "err": err,
                              "answer": body.get("answer", "")[:200]}, ensure_ascii=False))

    L.append(f"## Query Lambda の評価（`{FUNCTION}`、直接呼び出し）")
    L.append("")
    if len(questions) > 1:
        L.append("### 集計")
        L.append("")
        L.append(f"エスカレーション：{'有効' if ESCALATE else '無効（event.escalate=false）'}")
        L.append("")
        L.append("| モデル | 根拠 OK | 日本語で回答 | エスカレーション（回数 / 答えが出た） | 平均 入力 / 出力トークン | 平均時間 | 平均の推定費用 | うちエスカレーション分（合計） |")
        L.append("|---|---|---|---|---|---|---|---|")
        for model in MODELS:
            rs = [r for r in rows if r["model"] == model and r["status"] == 200]
            judged = [r for r in rs if "ok" in r]
            if not rs:
                L.append(f"| `{model}` | ❌ 全件失敗 | | | | | | |")
                continue
            ok = sum(1 for r in judged if r["ok"])
            tin = sum(r["body"]["usage"]["input_tokens"] for r in rs) / len(rs)
            tout = sum(r["body"]["usage"]["output_tokens"] for r in rs) / len(rs)
            lat = sum(r["elapsed"] for r in rs) / len(rs)
            costs = [r["cost"] for r in rs if r.get("cost") is not None]
            c = f"${sum(costs) / len(costs):.5f}" if costs else "-"
            ja = sum(1 for r in rs if r.get("ja"))
            esc_n = sum(1 for r in rs if r.get("escalated"))
            res_n = sum(1 for r in rs if r.get("rescued"))
            esc_costs = [r["esc_cost"] for r in rs if r.get("escalated") and r.get("esc_cost") is not None]
            ec = f"${sum(esc_costs):.5f}" if esc_costs else "$0"
            L.append(f"| `{model}` | {ok}/{len(judged)} | {ja}/{len(rs)} | {esc_n} / {res_n} | {tin:.0f} / {tout:.0f} | {lat:.1f}秒 | {c} | {ec} |")
        L.append("")

    L.append("### 質問ごと")
    L.append("")
    L.append("| 質問 | 部門 | モデル | 判定 | 回答（冒頭） | 引用した文書 | 入力 / 出力 | 時間（検索 / LLM） |")
    L.append("|---|---|---|---|---|---|---|---|")
    for r in rows:
        q, b = r["q"], r["body"]
        if r["err"] or r["status"] != 200:
            L.append(f"| {q['question']} | {q['department']} | `{r['model']}` | ❌ {r['status']} | {short(r['err'] or json.dumps(b, ensure_ascii=False))} | | | |")
            continue
        mark = {True: "✅", False: "❌"}.get(r.get("ok"), "—")
        kind = "NO_ANSWER" if b.get("no_answer") else "回答"
        if r.get("escalated"):
            esc = b.get("escalation", {})
            kind += f" ↑{b.get('model', '').split('.')[-1]}（{esc.get('reason')}{'、答えが出た' if esc.get('rescued') else ''}{'、失敗: ' + esc['error'] if esc.get('error') else ''}）"
        docs = ", ".join(f"{d['source']} {''.join(f'[{n}]' for n in d['citations'])}" for d in b.get("documents", [])) or "-"
        u, t = b.get("usage", {}), b.get("timings_ms", {})
        L.append(
            f"| {q['question']} | {','.join(b.get('departments', []))} | `{r['model']}` | {mark} {kind} | {short(b.get('answer'))} | "
            f"{docs.replace('|', '/')} | {u.get('input_tokens')} / {u.get('output_tokens')} | "
            f"{r['elapsed']:.1f}秒（{t.get('retrieve', '-')} / {t.get('llm', '-')} ms） |"
        )
    L.append("")
    L.append("> 判定：答えがある質問は「答えの文書を引用したか」、答えがない質問は「[NO_ANSWER] になったか」。")

    # ---- 2. 安全性のチェック（最初のモデルで）
    L.append("")
    L.append("### 安全性のチェック")
    L.append("")
    L.append("| ケース | 期待 | 結果 |")
    L.append("|---|---|---|")
    base_model = MODELS[0]
    checks = [
        ("不正な部門（`hr' OR 1=1`）", {"question": "有給休暇は何日？", "department": "hr' OR 1=1", "model_id": base_model},
         lambda s, b: s == 200 and b.get("departments") == ["general"], "部門 = general だけ"),
        ("大文字の部門（`HR`）", {"question": "有給休暇は何日？", "department": "HR", "model_id": base_model},
         lambda s, b: s == 200 and b.get("departments") == ["general"], "部門 = general だけ（丸めない）"),
        ("空の質問", {"question": "  ", "department": "hr"}, lambda s, b: s == 400, "400"),
        ("許可外のモデル", {"question": "test", "department": "hr", "model_id": "jp.anthropic.claude-opus-5-5"},
         lambda s, b: s == 400, "400"),
        ("API 経由の形でクレームなし", {"requestContext": {}, "body": json.dumps({"question": "test"})},
         lambda s, b: s == 401, "401"),
        ("API 経由の形で ID トークンのクレーム", {"requestContext": {"authorizer": {"jwt": {"claims": {"token_use": "id", "cognito:groups": "[hr]"}}}},
                                              "body": json.dumps({"question": "test"})},
         lambda s, b: s == 401, "401"),
    ]
    for name, event, check, expect in checks:
        status, body, _, err = invoke(event)
        ok = err is None and check(status, body)
        failures += 0 if ok else 1
        got = err or f"{status} {json.dumps(body, ensure_ascii=False)[:120]}"
        L.append(f"| {name} | {expect} | {'✅' if ok else '❌'} {short(got, 120)} |")

    # ---- 3. 回答の全文
    L.append("")
    L.append("### 回答の全文")
    for r in rows:
        if r["status"] != 200:
            continue
        b = r["body"]
        L.append("")
        L.append(f"<details><summary>{r['q']['question']}（{r['q']['department']} / {r['model']}）</summary>")
        L.append("")
        L.append(b.get("answer", ""))
        L.append("")
        for d in b.get("documents", []):
            L.append(f"- **{d['source']}** {''.join(f'[{n}]' for n in d['citations'])}：{d.get('summary') or '（要約なし）'}")
        if INCLUDE_CONTEXT:
            for s in b.get("sources", []):
                L.append(f"  - [{s['n']}] {s['source']} ({s.get('score')}){' ✓' if s.get('cited') else ''}: {short(s.get('text', ''), 150)}")
        L.append("")
        L.append("</details>")

    text = "\n".join(L) + "\n"
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text)
    if failures:
        print(f"::error::失敗が {failures} 件あります（呼び出しエラー / 安全性チェック）")
        sys.exit(1)


if __name__ == "__main__":
    main()