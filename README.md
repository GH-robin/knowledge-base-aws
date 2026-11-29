# knowledge-base-aws

An internal-knowledge RAG system on AWS that answers employee questions with citations, limited to the documents of the user's own department. It is a redesign of [knowledge-base-azure](https://github.com/GH-robin/knowledge-base-azure) for AWS, and has **no always-on compute at any layer**: ingestion, query and UI all scale to zero.

The guiding rule was **measure before adding**. Reranking, model escalation and semantic caching were each tested before being adopted. All three were dropped or narrowed, and the numbers below explain why.

> Personal project, built October–November 2026 with the AWS console, CloudShell and GitHub Actions only (no local tooling).

---

## Highlights

| | |
|---|---|
| **Cost** | Fixed cost is S3 and S3 Vectors storage only. The UI is served from the CloudFront flat-rate Free plan ($0). A typical answer costs ~$0.004 with Claude Haiku 4.5. |
| **Security** | Departments come only from Cognito groups, which only admins can change. Defence in depth: JWT authorizer → `token_use` check in Lambda → resource policy with no Function URL. 10 API cases and 16 browser cases (spoofing, tampering, ID token, XSS, CSP, CORS) all pass. |
| **Evidence-based design** | Reranking: no gain (MRR 1.00 without it). Escalation to a larger model: +39% cost, 0 answers improved. Semantic cache: paraphrases and different-answer questions overlap in distance, so the cache only matches near-identical wording (0.01) and requires exact department, version and number matches. |
| **Japan data residency** | All inference runs through `jp.` cross-region inference profiles, so it stays in Tokyo and Osaka. |

---

## Architecture

```mermaid
flowchart TB
    browser["Browser SPA (vanilla JS)<br/>token kept in memory only"] -->|"static files"| cf["CloudFront (OAC, Free plan)"] --> s3ui["S3 (private)"]
    browser -->|"Hosted UI, auth code + PKCE"| cognito["Cognito User Pool (Lite)<br/>groups = departments"]
    browser -->|"POST /ask, Bearer access token"| api["API Gateway HTTP API<br/>JWT authorizer, CORS, throttling"]
    api --> fn["Query Lambda (arm64)<br/>reserved concurrency 5"]

    fn -->|"in parallel"| cache["Answer cache<br/>S3 Vectors"]
    fn -->|"Retrieve k=5<br/>own dept + general"| kb["Bedrock Knowledge Base<br/>Titan V2 → S3 Vectors"]
    fn -->|"Converse"| llm["Claude Haiku 4.5 (jp. profile)"]
    fn -->|"document summaries"| ddb["DynamoDB"]

    docs["S3 documents<br/>department folders"] -->|"ObjectCreated"| meta["Metadata Lambda<br/>Nova 2 Lite: category / tags / summary"]
    meta -->|"sidecar .metadata.json (≤1 KB)"| docs
    meta -->|"Japanese summary"| ddb
    docs -->|"incremental sync"| kb

    gh["GitHub Actions (OIDC → IAM role)"] -.->|"sync-kb, query-test, cache-test,<br/>search-eval, deploy-ui"| fn
```

**Ingestion:** an upload triggers a Lambda that passes the raw document to Nova 2 Lite through the Converse API, so no parsing libraries are needed. Structured output comes from a forced tool call. `department` is taken from the folder name, never from the LLM. Filterable keys go into a sidecar file. The Japanese summary goes to DynamoDB, because KB metadata is limited to 1 KB and Japanese text takes 3 bytes per character.

**Query:** API Gateway validates the Cognito access token. The Lambda reads the department from the verified claims and ignores the request body. It searches the answer cache and runs Retrieve (filtered to the user's department plus `general`) in parallel, then has Haiku 4.5 answer with citations. A `[NO_ANSWER]` marker and citation clean-up are handled in code, not left to the prompt.

---

## Measured decisions

### Retrieval: k = 5, no reranker

Measured on an answer-chunk rank test: 20 candidates, filtered to the user's department.

| Method | Hit@5 | MRR | Avg. latency | Extra cost / query |
|---|---|---|---|---|
| **No rerank** | 6/6 | **1.00** | **0.49 s** | 0 |
| Amazon Rerank 1.0 | 6/6 | 1.00 | 0.80 s | +$0.001 |
| Cohere Rerank 3.5 | 6/6 | 0.92 | 0.66 s | +$0.002 |

S3 Vectors supports semantic search only (no hybrid search). It still ranked the answer chunk first for every question, including Japanese questions over English documents. `search-eval` is kept as a regression test for when the corpus grows.

### Answer model: Haiku 4.5 over Sonnet 4.6

Both models were equally faithful to the source PDF. Sonnet cost 3.1× more ($0.0111 vs $0.0036 per answer) and only added detail. Haiku 5.5 (about 1/10 of the cost) is wired up but waits on an account quota increase.

### Escalation to a larger model: disabled

The rule: when the small model returned `[NO_ANSWER]` or cited nothing despite having retrieved chunks, retry with Sonnet 4.6. Over 12 questions it fired twice, both on questions with no answer in the documents, and improved nothing at **+39% cost**. Precision errors never trigger it, because the small model *did* answer. The code is kept with the escalation model unset, so it can be re-enabled.

### Semantic cache: wording variants only

| Should match? | Cosine distance | Question pair |
|---|---|---|
| yes | 0.083 | 会議室は何時間まで予約できますか？ ↔ 会議室の予約は最大何時間ですか？ |
| **no** | **0.117** | 会議室は**何時間まで**予約できますか？ ↔ 会議室は**何日前から**予約できますか？ |
| yes | 0.461 | 有給休暇は何日もらえますか？ ↔ 有給は年に何日ありますか？ |
| **no** | **0.468** | **有給休暇**は何日もらえますか？ ↔ **病気休暇**は何日もらえますか？ |

Paraphrases and "similar but different answer" questions overlap completely, so a threshold that catches paraphrases returns wrong answers. The cache therefore:

- matches only near-identical wording (distance ≤ 0.01)
- requires exact matches on the department set, a version key (KB sync, model, prompt hash) and the numbers in the question
- skips `[NO_ANSWER]` and uncited answers
- runs in parallel with Retrieve

A hit returns in **~230 ms** versus ~1.5 s for a miss.

### Cost ceilings

API Gateway throttling is best effort: at rate 1 / burst 3, 23 of 40 requests sent over 4 seconds still got through. The reliable limit on concurrent Bedrock calls is Lambda reserved concurrency (5). The UI shows 429 and 503 as different messages.

---

## Security testing

| Layer | What it stops | Verified |
|---|---|---|
| JWT authorizer | Missing, tampered, expired or wrong-client tokens | 401 before Lambda is invoked |
| Lambda `token_use` check | **ID tokens**: the authorizer accepts them because `aud` matches | 401 from Lambda |
| Claims-only department, body ignored | Spoofing `department` / `model_id` in the request | Department and model unchanged |
| Resource policy, no Function URL | Bypassing API Gateway | No direct endpoint exists |
| Department input check | Filter-expression injection | Anything outside `[a-z0-9_-]` is dropped |
| UI: memory-only token, PKCE, `state` check | Token theft from storage, code interception | Local and session storage empty, `code` stripped from the URL |
| UI: DOM-built rendering, CSP `connect-src` limited to API + Cognito | XSS via model output (indirect prompt injection) | `<img onerror>` rendered as text, outbound `fetch` blocked |
| CORS restricted to the CloudFront origin | Use from other sites' JavaScript | Preflight rejected for other origins |

Also confirmed: **logout does not revoke issued access tokens**, because the authorizer only checks the signature and `exp`. Tokens are therefore kept in memory only, expire after 60 minutes and have no refresh token.

---

## Repository layout

```
.github/workflows/  verify-login, sync-kb, search-eval, query-test, cache-test, deploy-ui,
                    deploy-ingestion (CloudFormation; disabled while resources are console-built)
functions/metadata/ ingestion Lambda (pasted into the console)
functions/query/    query Lambda
ui/                 index.html (CSP meta), app.js (PKCE, safe rendering), style.css
scripts/            search_eval, query_test, cache_eval/cache_test, api_test, cognito_token
eval/               phase0-questions.json (with answer_must_match / must_not_match), cache-pairs.json
infra/              IAM policies, ingestion.yaml (CloudFormation for later codification)
```

Regression testing: every factual error found is pinned in the question set as a required pattern (for example `1\.25`) or a forbidden one (for example `15日以降`). Changing one sentence of the prompt changed unrelated answers, and this was reproducible at temperature 0, so every prompt change re-checks every question.

## Azure vs AWS

| | Azure | AWS |
|---|---|---|
| Retrieval | Hybrid (JA/EN keyword fields + vectors) | Vectors only; answer chunk still ranked 1st |
| Departments | Entra claims via APIM header overwrite | Cognito groups read from verified claims |
| UI | Streamlit on Container Apps (scale to zero) | Static SPA on S3 + CloudFront ($0) |
| Fixed cost | AI Search index storage + ACR Basic | S3 + S3 Vectors storage only |
| Quality eval | `azure-ai-evaluation`, 21 questions × 3 runs | Rank metrics + regex regression; LLM judge is next |

## Lessons worth sharing

- **"Can I call this model?" has four layers:** listed in a region → authorized → **service quota above 0** → an actual call succeeds. A zero quota shows up as `AccessDeniedException`.
- **Reranking inside Retrieve runs as the KB service role,** not the caller. The KB role needs `bedrock:Rerank`.
- **The console default is not necessarily your design.** Bedrock now defaults to *Managed* Knowledge Base, which has no chunking or vector-store options and different pricing.
- **Check settings that cannot be changed after creation before you create:** S3 Vectors non-filterable keys (put chunk text there, or every write fails), chunking strategy, and embedding model and dimension.
- **Flat-rate plans gate features:** custom CloudFront response-header policies need the Business plan, so the CSP moved into a `<meta>` tag.

## Status

Ingestion, query and UI are complete and verified. Next steps: switch to Haiku 5.5 once the quota is granted, add LLM-judged fact checking against the source, and codify everything in CloudFormation so the whole stack can be torn down at once.
