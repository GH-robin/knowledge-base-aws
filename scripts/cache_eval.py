"""フェーズ5：セマンティックキャッシュのしきい値を決める（Lambda もキャッシュも使わない）

eval/cache-pairs.json の質問の組を Titan V2（1024次元、正規化）で埋め込み、cosine 距離（= 1 - 類似度）を計算する。
  - should_hit=true  の組の距離は小さいほどよい（キャッシュに当たってほしい）
  - should_hit=false の組の距離は大きいほどよい（当たってはいけない）
「当たってほしい組の最大」と「当たってはいけない組の最小」の間にしきい値を置ければ、距離だけで区別できる。
重なっている場合は、数字の一致（nums）で救えるかも表示する。
"""

import json
import os
import re
import sys
import unicodedata

import boto3

REGION = os.environ["AWS_REGION"]
MODEL = os.environ.get("EMBED_MODEL_ID", "amazon.titan-embed-text-v2:0")
rt = boto3.client("bedrock-runtime", region_name=REGION)
_cache: dict[str, list[float]] = {}


def embed(text: str) -> list[float]:
    if text not in _cache:
        resp = rt.invoke_model(modelId=MODEL, body=json.dumps({"inputText": text, "dimensions": 1024, "normalize": True}))
        _cache[text] = json.loads(resp["body"].read())["embedding"]
    return _cache[text]


def distance(a: list[float], b: list[float]) -> float:
    return 1.0 - sum(x * y for x, y in zip(a, b))  # 正規化済みなので内積 = cosine 類似度


def nums(q: str) -> str:
    return ",".join(re.findall(r"\d+", unicodedata.normalize("NFKC", q))) or "-"


pairs = json.load(open(sys.argv[1], encoding="utf-8"))["pairs"]
rows = []
for p in pairs:
    d = distance(embed(p["a"]), embed(p["b"]))
    rows.append(p | {"distance": d, "nums_same": nums(p["a"]) == nums(p["b"])})

hit = [r for r in rows if r["should_hit"]]
miss = [r for r in rows if not r["should_hit"]]
# 数字の条件で区別できる組は、距離のしきい値を決めるときに除いてよい
miss_by_distance = [r for r in miss if r["nums_same"]]
max_hit = max(r["distance"] for r in hit)
min_miss = min((r["distance"] for r in miss_by_distance), default=1.0)

L = ["## セマンティックキャッシュのしきい値（cosine 距離 = 1 - 類似度）", ""]
L.append("| 当たるべきか | 距離 | 数字が同じか | 質問 A | 質問 B |")
L.append("|---|---|---|---|---|")
for r in sorted(rows, key=lambda r: r["distance"]):
    L.append(f"| {'当たってほしい' if r['should_hit'] else '当たってはいけない'} | {r['distance']:.4f} | "
             f"{'同じ' if r['nums_same'] else '**違う → 数字の条件で区別**'} | {r['a']} | {r['b']} |")
L.append("")
L.append(f"- 当たってほしい組の距離の最大：**{max_hit:.4f}**")
L.append(f"- 当たってはいけない組（数字が同じもの）の距離の最小：**{min_miss:.4f}**")
if max_hit < min_miss:
    th = (max_hit + min_miss) / 2
    L.append(f"- → 距離だけで区別できる。しきい値の候補：**{th:.3f}**（間の真ん中）")
else:
    safe = min_miss * 0.9
    covered = sum(1 for r in hit if r["distance"] <= safe)
    L.append(f"- → **重なっている**（距離だけでは区別できない）。安全側のしきい値 {safe:.3f} にすると、"
             f"当たってほしい {len(hit)} 組のうち {covered} 組だけが当たる")
text = "\n".join(L) + "\n"
print(text)
path = os.environ.get("GITHUB_STEP_SUMMARY")
if path:
    open(path, "a", encoding="utf-8").write(text)