# Technical PoC: Internal Knowledge Q&A on AWS with Department-Level Access Control

This technical PoC tests **whether employees can get cited answers from internal documents, limited to what their department is allowed to see, without any always-on compute**. It is a working RAG implementation on Amazon Bedrock, covering document ingestion, retrieval, answer generation, a web UI, evaluation, and security testing.

The guiding rule was **measure before adding**: reranking, model escalation and semantic caching were each measured, then dropped or narrowed.

| Item | Details |
|---|---|
| Positioning | Technical PoC: feasibility check and demo implementation for a specific set of problems. A personal project, not a client engagement |
| Technologies | Amazon Bedrock (Knowledge Bases, Converse API, Claude, Titan Embeddings, Nova), S3 Vectors, Lambda, API Gateway, Cognito, DynamoDB, CloudFront, GitHub Actions (OIDC), Python, vanilla JavaScript |
| Scope | Implemented: ingestion, query, web UI, evaluation scripts, security tests. Partial: infrastructure as code (ingestion template only; resources were built in the console) |

## Problems addressed (assumed scenario)

| Assumed problem | Approach | Result in this PoC |
|---|---|---|
| Employees spend time searching documents or asking the owning department | Natural-language Q&A with cited sources | Working end to end, from sign-in to cited answer |
| AI may reveal another department's documents | Filter retrieval by department, taken only from verified token claims | Spoofing and token tampering tests did not get through |
| Plausible but wrong answers, especially on numbers and date boundaries | Answer only from retrieved text, require citations, state when no answer is found, pin past errors as regression checks | Known errors are detected by rerunning the question set |
| Fixed cost is hard to justify for a low-traffic internal tool | Serverless services only | No always-on compute; about $0.004 per typical answer |
| Japanese questions against English documents | Vector search with a multilingual embedding model | Answer passage ranked first in 6 of 6 test questions |
| Inference must stay in Japan | Japan cross-region inference profiles | LLM inference stays in Tokyo and Osaka |

## Architecture

```mermaid
flowchart TB
    browser["Browser SPA (vanilla JS)<br/>token kept in memory only"] -->|"static files"| cf["CloudFront (OAC, Free plan)"] --> s3ui["S3 (private)"]
    browser -->|"Hosted UI, auth code + PKCE"| cognito["Cognito User Pool<br/>groups = departments"]
    browser -->|"question + access token"| api["API Gateway HTTP API<br/>JWT authorizer, CORS, throttling"]
    api --> fn["Query Lambda<br/>reserved concurrency 5"]

    fn -->|"in parallel"| cache["Answer cache<br/>S3 Vectors"]
    fn -->|"top 5 chunks<br/>own department + general"| kb["Bedrock Knowledge Base<br/>Titan V2 and S3 Vectors"]
    fn -->|"Converse"| llm["Claude Haiku 4.5"]
    fn -->|"document summaries"| ddb["DynamoDB"]

    docs["S3 documents<br/>department folders"] -->|"upload event"| meta["Metadata Lambda<br/>Nova 2 Lite: category, tags, summary"]
    meta -->|"metadata sidecar file"| docs
    meta -->|"Japanese summary"| ddb
    docs -->|"incremental sync"| kb
```

**Ingestion.** An upload triggers a Lambda that passes the raw document to Nova 2 Lite, so no parsing library is needed. The department comes from the folder name and is never decided by the model. Summaries are stored in DynamoDB because Knowledge Base metadata is limited to 1 KB.

**Query.** API Gateway validates the access token. The Lambda reads the department from the verified claims and ignores any department sent in the request body. Cache lookup and retrieval run in parallel, then Claude answers with citations. Handling of unanswerable questions and citation cleanup is done in code, not left to the prompt.

## Measured design decisions

### Retrieval: top 5, no reranker

| Method (6 questions, 20 candidates) | Hit@5 | MRR | Avg. latency | Extra cost per query |
|---|---|---|---|---|
| **No reranking** | 6/6 | **1.00** | **0.49 s** | 0 |
| Amazon Rerank 1.0 | 6/6 | 1.00 | 0.80 s | +$0.001 |
| Cohere Rerank 3.5 | 6/6 | 0.92 | 0.66 s | +$0.002 |

### Answer model: Claude Haiku 4.5

Haiku 4.5 and Sonnet 4.6 were equally faithful to the source document. Sonnet cost about 3 times more per answer ($0.0111 vs. $0.0036) and only added detail.

### Model escalation: disabled

Unanswered or uncited responses were retried with the larger model. Over 12 questions this fired twice, both on questions the documents could not answer. It improved nothing and added 39% to cost.

### Semantic cache: near-identical wording only

| Same answer expected? | Cosine distance | Question pair (translated from Japanese) |
|---|---|---|
| Yes | 0.083 | "Up to how many hours can I book a meeting room?" / "What is the maximum booking time for a meeting room?" |
| **No** | **0.117** | "**Up to how many hours** can I book a meeting room?" / "**How many days ahead** can I book a meeting room?" |
| Yes | 0.461 | Two phrasings of "How many days of paid leave do I get?" |
| **No** | **0.468** | "How many days of **paid leave**?" / "How many days of **sick leave**?" |

Paraphrases and different-answer questions overlap in distance, so a threshold loose enough to catch paraphrases returns wrong answers. The cache therefore:

- matches only near-identical wording (distance 0.01 or less)
- requires the same departments, numbers in the question, and version of documents, model and prompt
- never stores unanswered or uncited responses

A cache hit returns in about 230 ms, compared with about 1.5 s for a miss.

### Cost ceiling: Lambda concurrency, not API throttling

API Gateway throttling is best effort: at rate 1 and burst 3, 23 of 40 requests sent over 4 seconds still passed. Lambda reserved concurrency is what reliably caps concurrent Bedrock calls.

## Security testing

| Risk | Control | Verified behavior |
|---|---|---|
| Missing, tampered, expired or wrong-client token | JWT authorizer | Rejected before the Lambda runs |
| ID token used instead of access token | Token type check in the Lambda | Rejected |
| Department or model spoofed in the request | Values taken from claims and server settings | Request values ignored |
| Bypassing API Gateway | No Lambda Function URL | No direct public endpoint |
| Filter injection through group names | Character allowlist | Invalid values dropped |
| Token theft | Memory-only token, PKCE, state check | Nothing left in browser storage |
| Script injection through model output | Text-only rendering, Content Security Policy | Markup shown as plain text, outbound requests blocked |
| Calls from other websites | CORS limited to the UI origin | Preflight rejected |

Logout does not revoke an access token that has already been issued. The token is therefore kept in memory only, expires after 60 minutes, and has no refresh token in use.

A separate direct-invocation path, restricted by IAM, lets the evaluation scripts choose the department.

## Evaluation and regression testing

- Retrieval rank, answers, citations, cache behavior and API security are each checked by a script
- Every factual error found is added to the question set as a required or forbidden pattern
- Changing one sentence of the prompt changed unrelated answers, even at temperature 0, so every prompt change rechecks every question

## Design choices compared with an earlier Azure implementation

| Topic | Azure | AWS (this PoC) |
|---|---|---|
| Retrieval | Hybrid (keywords and vectors) | Vectors only, sufficient on the test set |
| Departments | Entra ID claims passed on by API Management | Cognito groups read from verified claims |
| UI | Streamlit on Container Apps | Static site on S3 and CloudFront |
| Fixed cost | Search index and container registry | Storage only |

## Lessons learned

- Being listed in a region does not mean a model can be called: authorization, a service quota above zero, and a real test call all need checking
- Reranking inside Knowledge Base retrieval runs under the Knowledge Base role, not the caller's
- Settings that cannot be changed later (vector index metadata keys, chunking, embedding model and dimensions) need checking before creation
- Low-cost flat-rate plans can restrict features, which affected how the Content Security Policy was set

## Limitations and path to production

| Current limitation | Needed for production |
|---|---|
| Small evaluation set; results do not represent production accuracy | Larger set based on real employee questions |
| Answer checks rely on patterns | Fact checking against the source, judged by a model |
| Resources built in the console | Full infrastructure as code |
| One question at a time, no conversation history | Follow-up question support |
| Vector search only | Re-evaluate retrieval as the document set grows |