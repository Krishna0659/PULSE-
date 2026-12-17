# Audit of 1451cad before implementation

Recursive inventory of 103 tracked files. Static review only. No existing automated test suite or CI workflow found.

* React Dashboard polls through the gateway. MerchantPanel, AlertFeed, StreamChart and acknowledge/dismiss controls depend on current merchant and alert routes. Keep their payloads stable.
* Gateway proxies auth and merchant APIs. Auth implements JWT and email OTP, with Redis and SMTP configuration. Duplicated JWT helpers can drift. Nullable users.merchant_id for analysts/admins and no explicit tenant column make blanket cross-merchant access unsafe. Require explicit scope for new operations.
* Ingestion owns POST /upload (pandas in memory), /simulate/start and /simulate/stop. UUID transactions include amount, currency, refund flag, status and source. Six SQL migrations cover merchants, users, transactions, daily aggregates, anomaly scores, alerts, audit, deduplication, history and auth. Unbounded frame sizes and mixed currency inputs need controls.
* Feature GET /merchants/{id}/features supplies daily metrics. Anomaly detect/analyze uses z scores, sustained flags, count CUSUM, Isolation Forest and domain classification with seasonal exceptions. No reproducible common holdout or measured leakage checks. Preserve this business path.
* Explain POST /merchants/{id}/explain uses google-genai and Gemini with rule fallback. Claude references in PRODUCT, TRD, READMEs and backend Compose are stale. Existing alerts and audit do not provide durable investigation execution or separate approval credentials.
* Two Compose definitions, Dockerfiles and Windows startup scripts. No verified cloud target. Missing bounded tool loop, tenant-scoped workflow store, durable scheduling, action deduplication, evaluation and tracing. Add an isolated local service with scoped read-only PostgreSQL import and sandbox-only writes. Keep existing JWT trust boundary separate.
