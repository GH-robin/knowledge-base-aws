"""フェーズ5：セマンティックキャッシュの動作確認（Lambda を直接呼ぶ）

キャッシュの版（SSM パラメータ）をテスト用の値に切り替えて、空のキャッシュから始める。最後に元の値に戻す。
Lambda は版を CACHE_VERSION_TTL 秒（既定60秒）メモリに持つので、切り替えるたびに待つ。
"""

import json
import os
import sys
import time

import boto3

REGION = os.environ["AWS_REGION"]
FUNCTION = os.environ["FUNCTION_NAME"]
PARAM = os.environ.get("CACHE_VERSION_PARAM", "/kb/cache-version")
WAIT = int(os.environ.get("VERSION_WAIT_SECONDS", "65"))

lam = boto3.client("lambda", region_name=REGION)
ssm = boto3.client("ssm", region_name=REGION)

ROOM = "会議室は何時間まで予約できますか？"
ROOM_VARIANT = "会議室は 何時間まで予約できますか"  # 空白あり・？なし（表記ゆれ）
ROOM_PARA = "会議室の予約は最大何時間ですか？"
JOIN15 = "15日に入社したら、有給休暇は入社した月からもらえますか？"
JOIN16 = "16日に入社したら、有給休暇は入社した月からもらえますか？"
TRAVEL = "出張の日当はいくらですか？"


def ask(question: str, department: str, **extra) -> dict:
    event = {"question": question, "department": department} | extra
    resp = lam.invoke(FunctionName=FUNCTION, Payload=json.dumps(event, ensure_ascii=False).encode())
    payload = json.loads(resp["Payload"].read())
    if resp.get("FunctionError"):
        raise RuntimeError(f"FunctionError: {payload}")
    body = json.loads(payload.get("body") or "{}")
    body["_status"] = payload.get("statusCode")
    return body


def set_version(value: str) -> None:
    ssm.put_parameter(Name=PARAM, Value=value, Type="String", Overwrite=True)
    print(f"cache version → {value}（Lambda が読み直すまで {WAIT} 秒待つ）", flush=True)
    time.sleep(WAIT)


original = ssm.get_parameter(Name=PARAM)["Parameter"]["Value"]
run_id = time.strftime("test-%Y%m%d-%H%M%S")
rows: list[tuple[str, str, bool, dict]] = []


def check(name: str, expect: str, body: dict, ok: bool) -> None:
    rows.append((name, expect, ok, body))
    c = body.get("cache", {})
    print(f"{'✅' if ok else '❌'} {name}: status={body['_status']} cache={json.dumps(c, ensure_ascii=False)} "
          f"total={body.get('timings_ms', {}).get('total')}ms answer={' '.join(body.get('answer', '').split())[:50]}",
          flush=True)


try:
    set_version(run_id)

    b = ask(ROOM, "general")
    check("① 初めての質問", "ミス、保存される", b, b["cache"].get("enabled") and not b["cache"]["hit"] and b["cache"].get("stored"))
    miss_ms = b.get("timings_ms", {}).get("total")

    b = ask(ROOM, "general")
    check("② 同じ質問", "ヒット（距離 ≒ 0）", b, b["cache"].get("hit") is True)
    hit_ms = b.get("timings_ms", {}).get("total")

    b = ask(ROOM_VARIANT, "general")
    check("②' 表記ゆれ（空白あり・？なし）", "ヒット（正規化で同じ文になる）", b, b["cache"].get("hit") is True)

    b = ask(ROOM_PARA, "general")
    # 言い換えが当たるかはしきい値しだいなので、合否にはせず距離を記録する
    check("③ 言い換え（記録のみ）", "ミスでよい（言い換えは対象外）", b, b["cache"].get("enabled") is True)

    b = ask(ROOM, "hr")
    check("④ 同じ質問・別の部門（general,hr）", "ミス（dept_key が違う）", b, b["cache"].get("hit") is False)

    b = ask(JOIN15, "hr")
    check("⑤ 15日に入社", "ミス、保存される", b, b["cache"].get("hit") is False)

    b = ask(JOIN16, "hr")
    check("⑥ 16日に入社（⑤とほぼ同じ文）", "ミス（nums が違う）、「翌月」と答える",
          b, b["cache"].get("hit") is False and "翌月" in b.get("answer", ""))

    b = ask(TRAVEL, "hr")
    check("⑦ 答えがない質問", "保存されない（NO_ANSWER）", b, b.get("no_answer") and not b["cache"].get("stored"))

    b = ask(TRAVEL, "hr")
    check("⑧ ⑦をもう一度", "ミス（NO_ANSWER は保存していない）", b, b["cache"].get("hit") is False)

    b = ask(ROOM, "general", cache=False)
    check("⑨ cache=false", "キャッシュを使わない", b, b["cache"].get("enabled") is False)

    set_version(run_id + "-2")
    b = ask(ROOM, "general")
    check("⑩ 版を変えたあとの②と同じ質問", "ミス（cache_ver が違う = 同期で無効化）", b, b["cache"].get("hit") is False)
finally:
    ssm.put_parameter(Name=PARAM, Value=original, Type="String", Overwrite=True)
    print(f"cache version を元に戻した → {original}")

failures = sum(1 for _, _, ok, _ in rows if not ok)
L = ["## セマンティックキャッシュの動作確認", "", "| ケース | 期待 | 結果 | 距離 | 合計時間 |", "|---|---|---|---|---|"]
for name, expect, ok, b in rows:
    c = b.get("cache", {})
    L.append(f"| {name} | {expect} | {'✅' if ok else '❌'} {'ヒット' if c.get('hit') else 'ミス'}"
             f"{'・保存' if c.get('stored') else ''}{' ・error ' + str(c.get('error') or c.get('store_error')) if c.get('error') or c.get('store_error') else ''} | "
             f"{c.get('distance', '-')} | {b.get('timings_ms', {}).get('total', '-')} ms |")
L += ["", f"ヒットの合計時間 {hit_ms} ms ／ ミス（RAG 全体）{miss_ms} ms"]
text = "\n".join(L) + "\n"
print(text)
path = os.environ.get("GITHUB_STEP_SUMMARY")
if path:
    open(path, "a", encoding="utf-8").write(text)
sys.exit(1 if failures else 0)