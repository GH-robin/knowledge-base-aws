"use strict";
// 社内ナレッジベース UI（素の JS、ビルドなし）
// - ログイン：Cognito Hosted UI（Classic）+ 認可コード + PKCE
// - トークン：アクセストークンをメモリにだけ置く（localStorage / sessionStorage に保存しない）
// - 表示：モデルの出力は textContent でだけ描画する（innerHTML は使わない）

(() => {
  const cfg = window.KB_CONFIG;
  const $ = (id) => document.getElementById(id);

  const MAX_CHARS = 1000;          // Lambda の MAX_QUESTION_CHARS と合わせる
  const EXPIRY_MARGIN_SEC = 60;    // 期限の60秒前から「切れた」とみなす

  let accessToken = null;          // メモリのみ。リロードで消える（設計判断 6-2）
  let tokenExp = 0;
  let busy = false;

  // ---------- 画面の切り替え・通知 ----------
  function show(view) {
    $("login-view").hidden = view !== "login";
    $("chat-view").hidden = view !== "chat";
    $("user-box").hidden = view !== "chat";
  }

  function notify(message, kind = "error") {
    const el = $("notice");
    el.textContent = message;
    el.className = `notice ${kind}`;
    el.hidden = !message;
  }

  // ---------- PKCE ----------
  function base64url(bytes) {
    let s = "";
    bytes.forEach((b) => { s += String.fromCharCode(b); });
    return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  function randomString(byteLength) {
    return base64url(crypto.getRandomValues(new Uint8Array(byteLength)));
  }

  async function sha256(text) {
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
    return new Uint8Array(digest);
  }

  async function startLogin() {
    const verifier = randomString(48);   // 64文字
    const state = randomString(16);
    // リダイレクトをまたぐ間だけ保存し、戻ったらすぐ消す
    sessionStorage.setItem("kb_pkce_verifier", verifier);
    sessionStorage.setItem("kb_oauth_state", state);

    const params = new URLSearchParams({
      response_type: "code",
      client_id: cfg.clientId,
      redirect_uri: cfg.redirectUri,
      scope: "openid",
      state,
      code_challenge: base64url(await sha256(verifier)),
      code_challenge_method: "S256",
    });
    location.assign(`${cfg.cognitoDomain}/oauth2/authorize?${params}`);
  }

  async function handleCallback(params) {
    const code = params.get("code");
    const state = params.get("state");
    const expectedState = sessionStorage.getItem("kb_oauth_state");
    const verifier = sessionStorage.getItem("kb_pkce_verifier");
    sessionStorage.removeItem("kb_oauth_state");
    sessionStorage.removeItem("kb_pkce_verifier");
    // 認可コードを URL・履歴に残さない
    history.replaceState(null, "", location.pathname);

    if (!code || !state || state !== expectedState || !verifier) {
      throw new Error("サインインの確認に失敗しました（state が一致しません）。もう一度サインインしてください。");
    }

    const res = await fetch(`${cfg.cognitoDomain}/oauth2/token`, {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: new URLSearchParams({
        grant_type: "authorization_code",
        client_id: cfg.clientId,
        code,
        redirect_uri: cfg.redirectUri,
        code_verifier: verifier,
      }),
    });
    if (!res.ok) {
      throw new Error(`トークンの取得に失敗しました（${res.status}）。もう一度サインインしてください。`);
    }
    const tokens = await res.json();
    // id_token / refresh_token は使わない・保存しない
    setToken(tokens.access_token);
  }

  // ---------- トークン ----------
  function decodeJwtPayload(token) {
    const part = token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/");
    const bytes = Uint8Array.from(atob(part), (c) => c.charCodeAt(0));
    return JSON.parse(new TextDecoder().decode(bytes));
  }

  function setToken(token) {
    const claims = decodeJwtPayload(token);   // 表示用。検証は API Gateway が行う
    accessToken = token;
    tokenExp = claims.exp || 0;
    $("user-name").textContent = claims.username || "";
    const groups = claims["cognito:groups"] || [];
    $("user-groups").textContent = `部門：${["general", ...groups].join(", ")}`;
  }

  function tokenUsable() {
    return accessToken && Date.now() / 1000 < tokenExp - EXPIRY_MARGIN_SEC;
  }

  function logout() {
    accessToken = null;
    const params = new URLSearchParams({ client_id: cfg.clientId, logout_uri: cfg.redirectUri });
    location.assign(`${cfg.cognitoDomain}/logout?${params}`);
  }

  // ---------- API ----------
  const STATUS_MESSAGES = {
    400: "質問が空か、長すぎます（1,000文字まで）。",
    401: "サインインの有効期限が切れたか、認証に失敗しました。もう一度サインインしてください。",
    429: "混み合っています（API Gateway の流量制限）。数秒待ってから送信してください。",
    503: "同時に処理できる上限に達しています。少し待ってから送信してください。",
  };

  async function ask(question) {
    const started = performance.now();
    let res;
    try {
      res = await fetch(cfg.apiUrl, {
        method: "POST",
        headers: { Authorization: `Bearer ${accessToken}`, "Content-Type": "application/json" },
        body: JSON.stringify({ question }),   // 部門は送らない（API がトークンから決める）
      });
    } catch (e) {
      // CORS ヘッダーのない応答（API Gateway のエラーの一部）もここに来る。status は読めない
      return { ok: false, message: "通信できませんでした。混雑による制限で応答が読めない場合もあります。少し待ってから再試行してください。" };
    }
    const elapsed = Math.round(performance.now() - started);
    let body = null;
    try { body = await res.json(); } catch (e) { /* JSON 以外 */ }

    if (res.ok) return { ok: true, data: body || {}, elapsed };
    if (res.status === 401) accessToken = null;
    const message = STATUS_MESSAGES[res.status] || `サーバーでエラーが発生しました（${res.status}）。`;
    return { ok: false, status: res.status, message, body };
  }

  // ---------- 描画（すべて textContent） ----------
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  // レスポンスの形（フェーズ5で確認）：
  //   documents: [{source: "hr/leavepolicy.pdf", department, summary, citations: [1]}]  … 引用した文書（ファイル単位）
  //   sources:   [{n, source, department, score, cited}]                              … 検索したチャンク（引用していないものを含む）
  //   画面の出典は documents だけを使う。sources は「レスポンス（JSON）」で見られる
  function fileName(source) {
    return String(source || "").split("/").pop();
  }

  // "jp.anthropic.claude-haiku-4-5-20251001-v1:0" → "Haiku 4.5"
  function modelLabel(id) {
    const m = /claude-([a-z]+)-(\d+)-(\d+)/.exec(String(id || ""));
    if (!m) return id || "";
    return `${m[1].charAt(0).toUpperCase()}${m[1].slice(1)} ${m[2]}.${m[3]}`;
  }

  function addUserMessage(text) {
    const li = el("li", "msg user");
    li.appendChild(el("div", "bubble", text));
    $("messages").appendChild(li);
    li.scrollIntoView({ block: "end" });
  }

  function addPending() {
    const li = el("li", "msg assistant");
    li.appendChild(el("div", "bubble muted", "回答を作成しています…"));
    $("messages").appendChild(li);
    li.scrollIntoView({ block: "end" });
    return li;
  }

  function renderAnswer(li, data, elapsed) {
    li.replaceChildren();
    const bubble = el("div", data.no_answer ? "bubble no-answer" : "bubble");
    bubble.appendChild(el("p", "answer", data.answer || "（回答が空でした）"));

    // 引用した文書（no_answer のときは出さない）
    const docs = !data.no_answer && Array.isArray(data.documents) ? data.documents : [];
    if (docs.length) {
      const box = el("div", "sources");
      box.appendChild(el("p", "sources-title", "出典"));
      const ul = el("ul");
      docs.forEach((d) => {
        const item = el("li");
        const nums = Array.isArray(d.citations) && d.citations.length
          ? d.citations.map((n) => `[${n}]`).join("") + " " : "";
        item.appendChild(el("span", "source-name", `${nums}${fileName(d.source)}`));
        if (d.department) item.appendChild(el("span", "source-dept", d.department));
        if (d.summary) item.appendChild(el("span", "source-summary", d.summary));
        ul.appendChild(item);
      });
      box.appendChild(ul);
      bubble.appendChild(box);
    }

    // 部門・モデル・キャッシュ・時間（確認用の小さな行）
    const meta = [];
    if (Array.isArray(data.departments)) meta.push(`部門 ${data.departments.join(", ")}`);
    if (data.cache && data.cache.hit) meta.push("キャッシュから回答");
    else if (data.model) meta.push(modelLabel(data.model));
    if (typeof elapsed === "number") meta.push(`${(elapsed / 1000).toFixed(1)}秒`);
    if (meta.length) bubble.appendChild(el("p", "meta", meta.join(" ・ ")));

    const raw = el("details", "raw");
    raw.appendChild(el("summary", null, "レスポンス（JSON）"));
    raw.appendChild(el("pre", null, JSON.stringify(data, null, 2)));
    bubble.appendChild(raw);

    li.appendChild(bubble);
  }

  function renderError(li, result) {
    li.replaceChildren();
    const bubble = el("div", "bubble error", result.message);
    if (result.status === 401) {
      const btn = el("button", "secondary", "もう一度サインイン");
      btn.type = "button";
      btn.addEventListener("click", startLogin);
      bubble.appendChild(document.createElement("br"));
      bubble.appendChild(btn);
    }
    li.appendChild(bubble);
  }

  // ---------- 入力 ----------
  async function submit() {
    if (busy) return;
    const input = $("question");
    const question = input.value.trim();
    if (!question) return;
    if (!tokenUsable()) {
      notify("サインインの有効期限が切れました。もう一度サインインしてください。");
      show("login");
      return;
    }

    busy = true;
    $("send-btn").disabled = true;   // 連打を防ぐ（429 の予防）
    notify("");
    addUserMessage(question);
    input.value = "";
    updateCount();
    const pending = addPending();

    const result = await ask(question);
    if (result.ok) renderAnswer(pending, result.data, result.elapsed);
    else renderError(pending, result);

    busy = false;
    $("send-btn").disabled = false;
    input.focus();
  }

  function updateCount() {
    $("char-count").textContent = `${$("question").value.length} / ${MAX_CHARS}`;
  }

  // ---------- 起動 ----------
  async function init() {
    if (!cfg || !cfg.cognitoDomain || !cfg.clientId || !cfg.redirectUri || !cfg.apiUrl) {
      notify("設定（config.js）が読み込めません。deploy-ui ワークフローを確認してください。");
      return;
    }

    $("login-btn").addEventListener("click", startLogin);
    $("logout-btn").addEventListener("click", logout);
    $("ask-form").addEventListener("submit", (e) => { e.preventDefault(); submit(); });
    $("question").addEventListener("input", updateCount);
    $("question").addEventListener("keydown", (e) => {
      // 日本語入力の変換確定（isComposing）では送らない
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && !e.isComposing) {
        e.preventDefault();
        submit();
      }
    });

    const params = new URLSearchParams(location.search);
    if (params.has("error")) {
      history.replaceState(null, "", location.pathname);
      notify(`サインインに失敗しました：${params.get("error_description") || params.get("error")}`);
      show("login");
      return;
    }
    if (params.has("code")) {
      try {
        await handleCallback(params);
        show("chat");
        $("question").focus();
      } catch (e) {
        notify(e.message);
        show("login");
      }
      return;
    }
    show("login");
  }

  init();
})();