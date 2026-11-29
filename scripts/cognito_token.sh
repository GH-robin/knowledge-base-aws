#!/usr/bin/env bash
# フェーズ3：Cognito のテストユーザーでサインインし、アクセストークンの中身を確認する（CloudShell 用）
#
# 使い方:
#   export COGNITO_CLIENT_ID=<App client ID>
#   bash cognito_token.sh <ユーザー名>
#
# - パスワードは画面に表示せずに入力（シェルの履歴にも残らない）
# - アクセストークンは ~/.kb-token-<ユーザー名>、ID トークンは ~/.kb-idtoken-<ユーザー名> に保存（権限 600）
# - トークンの署名はここでは検証しない（中身を見るだけ）。検証は API Gateway の JWT オーソライザーが行う
set -euo pipefail

user="${1:?ユーザー名を指定してください}"
client_id="${COGNITO_CLIENT_ID:?COGNITO_CLIENT_ID を export してください}"
region="${AWS_REGION:-ap-northeast-1}"

read -r -s -p "Password for ${user}: " password
echo

result=$(aws cognito-idp initiate-auth --region "$region" \
  --auth-flow USER_PASSWORD_AUTH --client-id "$client_id" \
  --auth-parameters "USERNAME=${user},PASSWORD=${password}" \
  --query "[AuthenticationResult.AccessToken, AuthenticationResult.IdToken]" --output text)
unset password
token=$(echo "$result" | cut -f1)
id_token=$(echo "$result" | cut -f2)

if [ -z "$token" ] || [ "$token" = "None" ]; then
  echo "トークンを取得できませんでした（チャレンジが返った可能性があります。ユーザーの状態が CONFIRMED か確認）" >&2
  exit 1
fi

umask 077
echo -n "$token" > "$HOME/.kb-token-${user}"
echo -n "$id_token" > "$HOME/.kb-idtoken-${user}"   # フェーズ4の「ID トークンは拒否されるか」のテスト用

# JWT の payload（2つ目の部分）を base64url デコードして、確認したい項目だけ表示
python3 - "$token" <<'PY'
import base64, json, sys, time
payload = sys.argv[1].split(".")[1]
payload += "=" * (-len(payload) % 4)
c = json.loads(base64.urlsafe_b64decode(payload))
keys = ["iss", "client_id", "token_use", "sub", "username", "cognito:groups", "scope"]
for k in keys:
    print(f"{k:16}: {c.get(k, '（なし）')}")
print(f"{'expires in':16}: {int(c['exp'] - time.time())} 秒")
PY
echo "saved: ~/.kb-token-${user}"
