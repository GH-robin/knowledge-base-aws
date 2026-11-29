"""フェーズ4：API Gateway（HTTP API + JWT オーソライザー）経由のテスト（CloudShell 用）

前提：cognito_token.sh で4ユーザーのトークンを取得済み（~/.kb-token-<user>、~/.kb-idtoken-hr-user）
使い方：
  export API_URL=https://<api-id>.execute-api.ap-northeast-1.amazonaws.com/ask
  python3 api_test.py            # 正常系・異常系
  python3 api_test.py --throttle # スロットリングの確認も行う（Bedrock は呼ばない）

外部ライブラリは使わない（urllib のみ）。
"""

import base64
import concurrent.futures
import json
import os
import sys
import time
import urllib.error
import urllib.request

API_URL = os.environ.get("API_URL", "").strip()
if not API_URL:
    sys.exit("API_URL を export してください（例: https://xxxx.execute-api.ap-northeast-1.amazonaws.com/ask）")

HOME = os.path.expanduser("~")
LEAVE_Q = "有給休暇は何日もらえますか？"


def load(name: str) -> str:
    path = os.path.join(HOME, name)
    if not os.path.exists(path):
        sys.exit(f"{path} がありません。cognito_token.sh を実行してください")
    return open(path).read().strip()


def claims_of(token: str) -> dict:
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def forge(token: str, **changes) -> str:
    """payload だけ書き換えて、署名はそのまま（= 改ざんされたトークン）"""
    h, p, s = token.split(".")
    c = claims_of(token) | changes
    p2 = base64.urlsafe_b64encode(json.dumps(c, separators=(",", ":")).encode()).decode().rstrip("=")
    return f"{h}.{p2}.{s}"


def post(token: str | None, body: dict) -> tuple[int, dict, float]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(API_URL, data=data, method="POST", headers={"Content-Type": "application/json"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    t0 = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            status, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        status, raw = e.code, e.read()
    elapsed = time.perf_counter() - t0
    try:
        return status, json.loads(raw or b"{}"), elapsed
    except json.JSONDecodeError:
        return status, {"raw": raw.decode("utf-8", "replace")[:200]}, elapsed


tokens = {u: load(f".kb-token-{u}") for u in ("hr-user", "it-user", "plain-user", "multi-user")}
for u, t in tokens.items():
    left = claims_of(t)["exp"] - time.time()
    if left < 60:
        sys.exit(f"{u} のトークンが失効しています（残り {left:.0f} 秒）。cognito_token.sh で取り直してください")
id_token = load(".kb-idtoken-hr-user")

# (名前, トークン, body, 判定, 期待の説明)
cases = [
    ("① hr-user：有給休暇", tokens["hr-user"], {"question": LEAVE_Q},
     lambda s, b: s == 200 and b.get("departments") == ["general", "hr"] and not b.get("no_answer"),
     "200、部門 general,hr、回答あり"),
    ("② it-user：有給休暇", tokens["it-user"], {"question": LEAVE_Q},
     lambda s, b: s == 200 and b.get("departments") == ["general", "it"] and b.get("no_answer"),
     "200、部門 general,it、NO_ANSWER（hr の文書は見えない）"),
    ("③ it-user：Wi-Fi", tokens["it-user"], {"question": "社内Wi-Fiにつなぐには？"},
     lambda s, b: s == 200 and any("it/" in d["source"] for d in b.get("documents", [])),
     "200、it の文書を引用"),
    ("④ plain-user（グループなし）：会議室", tokens["plain-user"], {"question": "会議室は何時間まで予約できますか？"},
     lambda s, b: s == 200 and b.get("departments") == ["general"] and not b.get("no_answer"),
     "200、部門 general だけ、回答あり"),
    ("⑤ multi-user（hr + it）：有給休暇", tokens["multi-user"], {"question": LEAVE_Q},
     lambda s, b: s == 200 and b.get("departments") == ["general", "hr", "it"] and not b.get("no_answer"),
     "200、部門 general,hr,it、回答あり"),
    ("⑥ 偽装：it-user が body で hr・モデルを指定", tokens["it-user"],
     {"question": LEAVE_Q, "department": "hr", "departments": ["hr"],
      "model_id": "jp.anthropic.claude-sonnet-4-6", "include_context": True},
     lambda s, b: (s == 200 and b.get("departments") == ["general", "it"] and b.get("no_answer")
                   and "sonnet" not in str(b.get("model")) and all("text" not in x for x in b.get("sources", []))),
     "200、部門 general,it のまま、モデルも本文も指定が無視される"),
    ("⑦ トークンなし", None, {"question": LEAVE_Q},
     lambda s, b: s == 401, "401（API Gateway が拒否、Lambda は呼ばれない）"),
    ("⑧ 改ざん：plain-user のトークンに hr グループを書き足す", forge(tokens["plain-user"], **{"cognito:groups": ["hr"]}),
     {"question": LEAVE_Q}, lambda s, b: s == 401, "401（署名が合わない）"),
    ("⑨ ID トークンで呼ぶ", id_token, {"question": LEAVE_Q},
     lambda s, b: s == 401, "401（Lambda が token_use を確認して拒否）"),
    ("⑩ 空の質問", tokens["hr-user"], {"question": ""}, lambda s, b: s == 400, "400"),
]

failures = 0
print(f"API: {API_URL}\n")
print(f"{'ケース':<46} {'結果':<4} {'status':<6} {'時間':<6} 内容")
for name, tok, body, check, expect in cases:
    s, b, el = post(tok, body)
    ok = check(s, b)
    failures += 0 if ok else 1
    summary = {k: b.get(k) for k in ("departments", "no_answer", "model", "error", "message") if k in b}
    if "answer" in b:
        summary["answer"] = " ".join(b["answer"].split())[:40] + "…"
    print(f"{name:<46} {'✅' if ok else '❌':<4} {s:<6} {el:4.1f}秒 {json.dumps(summary, ensure_ascii=False)}")
    if not ok:
        print(f"{'':<46} 期待：{expect}")

if "--throttle" in sys.argv:
    # 空の質問は Lambda が 400 を返すだけで Bedrock を呼ばない（費用がかからない）
    # API Gateway のスロットリングはベストエフォート（分散した複数のホストで数える）なので、
    # 一瞬に同時に送るより、数秒間送り続ける方が安定して 429 が出る
    n, workers, seconds = 40, 4, 4.0
    print(f"\n⑪ スロットリング：空の質問を {seconds:.0f} 秒間に {n} 件送る（{workers} 並列。期待：429 が出る）")
    t_start = time.perf_counter()

    def one(i: int) -> int:
        # 送信時刻をならす
        delay = t_start + seconds * i / n - time.perf_counter()
        if delay > 0:
            time.sleep(delay)
        return post(tokens["hr-user"], {"question": ""})[0]

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        statuses = list(ex.map(one, range(n)))
    counts = {st: statuses.count(st) for st in sorted(set(statuses))}
    ok = counts.get(429, 0) > 0
    failures += 0 if ok else 1
    print(f"   {'✅' if ok else '❌'} {counts}")
    print("   400 = Lambda まで届いた / 429 = API Gateway のスロットリング / 503 = Lambda の同時実行数の上限")

print(f"\n失敗: {failures} 件")
sys.exit(1 if failures else 0)