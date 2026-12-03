# Card: auth check

Code: `BearerAuthMiddleware` and `verify_token` in [`src/pg_mcp/auth.py`](../../src/pg_mcp/auth.py)

## The question

"How do you check an API token without leaking it through timing or logs?"

## How to catch it

Store only a hash of each token. Hash what the client presents and compare with `hmac.compare_digest` against every stored hash, without stopping at the first match. Never log the header. Decide 401 (who are you) before 403 (what may you do).

## Flowchart

```mermaid
flowchart TD
    A["HTTP request"] --> B["hash bearer token, compare with every stored sha256"]
    B --> L{"over the rate limit? (token ID, or client address without a match)"}
    L -- yes --> R0["429 + Retry-After, audit rate_limited"]
    L -- no --> C{"match?"}
    C -- no --> R1["401 + WWW-Authenticate: Bearer, audit unauthorized"]
    C -- yes --> D[["read body up to 1 MB"]]
    D --> E{"clean JSON, no duplicate keys?"}
    E -- no --> R2["400"]
    E -- yes --> F{"every tools/call allowed for this token?"}
    F -- no --> R3["403, audit forbidden (registered names only)"]
    F -- yes --> G["replay body to the MCP app, token ID and tools in request state"]
    G --> H["tools/list answers with this token's tools only"]
```

## Slips (what changed)

- stdio only had the local operating-system user as identity. HTTP mode adds tokens with per-tool lists.
- Duplicate JSON keys are refused, after noticing that `{"name":"inspect_schema","name":"query"}` could be read one way by the middleware and another by a different parser. Test: `tests/test_http_auth.py::test_duplicate_keys_are_400`.

- A `401` or `403` left no audit record, only an access-log line, so the attempt an operator most needs to see was invisible. Now each one writes `outcome: "unauthorized"` (with the client address) or `"forbidden"` (with the refused tool names, unregistered ones as `?`), never the token or the body; the refusal is still sent if the write fails. Tests: `test_401_is_audited_without_the_token`, `test_403_is_audited_with_the_tool_never_the_token`, `test_403_record_never_holds_client_chosen_tool_names`.

## Interviewer questions

| Question | How the code answers |
|---|---|
| Why hash tokens at rest? | A leaked env file or process dump shows hashes, not usable tokens. `load_tokens` refuses anything that is not 64 hex characters. |
| Why constant time? | `==` on bytes can stop at the first difference. `test_compare_is_constant_time_and_checks_every_entry` checks one `compare_digest` call per entry. |
| How do you know tokens are not logged? | `test_tokens_never_logged` captures all loggers at DEBUG during good and bad requests and searches for the tokens; the audit file and error bodies are checked too. |
| Is this what the MCP spec asks for? | No. The spec describes OAuth 2.1-based authorization for HTTP. This is a static-token simplification for a single operator, stated in SECURITY.md. |

## Twists

- "A token with access to `inspect_schema` only calls `tools/list`?" Allowed: listing is not calling, but the list shows only `inspect_schema` (`filter_tools_list_per_token` in `http_app.py` reads the token's tools from the request state the middleware set). Calls outside the list are still 403. Tests: `test_tools_list_needs_a_token_but_no_tool_right`, `test_tools_list_differs_per_token`, `test_unlisted_tools_are_still_refused`.
- "Someone floods the endpoint or guesses tokens?" In-process token buckets (`ratelimit.py`): per token ID, and per client address for requests without a valid token, checked before 401 and 403. Over the limit: `429` with `Retry-After` and audit records that count every `429` without writing one line per `429`. Tests: `tests/test_rate_limit.py`.
- "Rotation?" Add a second entry with the new hash, move the client, remove the old entry, restart.
- "Exposed beyond loopback?" Default bind is `127.0.0.1`; other binds need `PG_MCP_ALLOWED_HOSTS` and should sit behind TLS.
