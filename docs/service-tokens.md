# Service tokens

For people who run a service that calls Core API: a poller, a dashboard, an
automation role, a bastion host. It describes the managed service token your
service authenticates with, what the API answers when something is wrong, and
what your client is expected to do about it. The [last section](#for-operators)
is for the people who run a Core API deployment and issue the tokens.

## What a managed token is

A managed service token is a credential issued to **one service**, by an
operator of the deployment you call. It looks like this:

```
fabt_0123456789abcdef_EXAMPLE-ONLY-NOT-A-REAL-TOKEN-0000000000000
```

- `fabt_` marks it as a managed token.
- The 16 hex characters after it are the **token id**. It is not secret: it
  identifies the token in rate limiting and in logs.
- Everything after the second underscore is the **secret**.

Core API stores only a SHA-256 hash of the token. **The full token is shown
once**, in the response to the request that created it or rotated it. Nobody
can read it back afterwards, the operator included. If you lose it, ask for a
rotation; the old value cannot be recovered.

Treat the whole string as a password. Keep it in a secret store or a file only
your service can read. Do not put it on a command line, in a URL, in a ticket
or in a repository.

## How to send it

Send the token in the `Authorization` header, on every request:

```
Authorization: Bearer fabt_0123456789abcdef_EXAMPLE-ONLY-NOT-A-REAL-TOKEN-0000000000000
```

```bash
curl -sS -H "Authorization: Bearer $(cat /path/to/token-file)" \
  "https://<core-api-host>/<path>"
```

The header must be **exactly** `Authorization: Bearer fabt_…`: the word
`Bearer` with a capital `B`, one space, then the token as issued, with nothing
before or after it. A lowercase `bearer`, a different scheme, extra whitespace
or a token placed anywhere else in the request (a query parameter, a cookie, a
body field) does not authenticate.

This is the same for an API consumer and for a bastion host calling the bastion
key endpoint, `GET /bastionkeys`.

### A `fabt_` credential is decided on its own

When a request carries a `fabt_` credential, that credential alone decides the
outcome. If it is rejected, nothing else on the request is tried in its place.

On `GET /bastionkeys` this matters during the changeover from the older shared
secret: if the `Authorization` header carries a `fabt_` token and the token is
rejected, the answer is a `401` **even if a correct `secret` query parameter is
on the same request**. The `secret` parameter is not looked at. A client that
has switched to a token should stop sending `secret` (see
[Older credentials](#older-credentials)).

## What a token may do

A token is issued in one **class**, and a class is granted a fixed set of
operations. The classes are `readonly`, `services`, `storage_operator` and
`bastion`. The operations each class is granted are listed per operation in
`server/swagger_server/auth_policy.yaml` (`token_classes`).

An operator can narrow a token further, to a named list of operations. A token
narrowed this way works on those operations only, even where its class is
granted more. Ask the operator which operations your token was issued for if
you are not sure.

A **`bastion`** token works on exactly one operation, `GET /bastionkeys`. It
does not authenticate anywhere else in the API. The reverse also holds: a token
of any other class is rejected on `GET /bastionkeys`.

No service token of any class can create, list, rotate or revoke service
tokens.

## Expiry and renewal

A token is normally issued with an expiry date. From that moment on it stops
authenticating, and every request made with it is answered as described under
[401](#401-unauthorized). Nothing in the response says the cause is expiry.

Your operator can tell you your token's expiry date. A deployment's operators
are warned ahead of time (see [Expiry signals](#expiry-signals)), but the token
is yours: note the date, and ask for a renewal before it.

A token is renewed by **rotating** it. Only an operator can do that. From your
side:

1. The operator rotates the token and gives you the new value. It is a new
   credential: a new token id and a new secret.
2. **The old value stops working at once**, the moment the rotation is done.
   There is no period in which both are accepted.
3. You install the new value and restart or reload your service.

Because of step 2, agree the time with the operator, and be ready to install
the new value straight away. Between the rotation and your reload, your
requests are rejected.

If a token is ever exposed, tell the operator. A rotation replaces it; a
revocation ends it for good, and a revoked token cannot be brought back.

## What the answers mean

### 401 Unauthorized

The credential was not accepted. The causes are, among others: the header is
not in the exact form above; the token is unknown, mistyped or truncated; it
has expired; it has been rotated or revoked; it is being used on an operation
it was not issued for; it is of the wrong class for the endpoint.

```json
{
    "errors": [
        {
            "details": "Login or Valid Token required: ...",
            "message": "Unauthorized"
        }
    ],
    "size": 1,
    "status": 401,
    "type": "error"
}
```

The response does not say which cause applies, on purpose. The operator can
find the reason in the deployment's logs from your token id.

**A client must treat a 401 as a failure. It is never an empty result.** A 401
carries no data: it does not mean "there are no keys", "there are no quotas" or
"nothing has changed". A client that reads it that way will act on a state that
does not exist. For a bastion host that would mean removing every user's key.
On a 401:

- stop, keep whatever state you had from the last successful call, and do not
  apply the response;
- report the failure where a person will see it (exit non-zero, raise, alert);
- **do not retry in a loop.** The same request with the same token gets the
  same answer until someone changes the token.

The same rule applies to every status that is not a success: check the HTTP
status before reading the body.

One more case to know about. A few read endpoints also answer callers who
present no credential at all, with public data only. On those endpoints a
rejected token is not a 401: the request is answered as if it had come without
a credential. If such an endpoint suddenly returns less than it used to, check
the token.

### 403 Forbidden

The token was accepted, but it is not permitted to do this: the operation is
not one its class is granted. Some operations answer this case with a 401
instead. Either way, retrying does not help; the token or the request is wrong
for the job.

### 429 Too Many Requests

The request was refused by the rate limit in front of the API. It never reached
the application, and nothing was changed by it.

Managed tokens are limited **per token**. Every request made with the same
token draws on the same allowance, wherever it comes from, so several instances
of a service that share one token share one allowance. Tokens do not affect
each other.

The configuration shipped in `nginx/default.conf.template` allows each token a
steady **30 requests per second**, with a **burst of 100** requests above that
served without delay. Requests beyond the burst are refused immediately, not
queued. A deployment can set different numbers; ask its operators if your
service needs to run close to the limit.

`GET /bastionkeys` has a second limit that applies to the endpoint as a whole,
whoever is calling and with whatever credential: **10 requests per second**
with a **burst of 20**, shared by every caller of that path. A bastion token is
subject to both.

A 429 response:

- comes from the proxy, so its body is not the API's JSON error format. Do not
  try to parse it;
- carries no `Retry-After` header.

What a client is expected to do:

- **Retry, but later, and more slowly each time.** Wait before the first retry
  (a second is a reasonable start), double the wait on each further 429, add
  some random jitter, and cap the number of attempts. Then fail, as for any
  other error.
- **Do not retry immediately, and do not retry in parallel.** Each rejected
  request still counts against the allowance, so a tight retry loop keeps the
  limit tripped.
- **Pace the work.** If your service sends bursts (a sweep over many ids, for
  example), spread them so the sustained rate stays under the limit. A client
  that sees 429 regularly is sending too fast, and the fix is in the client.
- A 429 is not an empty result either. Keep your previous state.

## Older credentials

Two older ways of authenticating still work for now:

- the **shared tokens**: a single value per class, sent as
  `Authorization: Bearer <value>` and shared by every service of that class;
- the **`secret` query parameter** on `GET /bastionkeys`.

Both are **deprecated and will be removed**. A request URL is written to access
logs, so a secret in the query string is recorded on every call; a shared token
cannot be limited to one service's operations, traced to one service, or
replaced for one service without replacing it for all of them.

If your service still uses one of these, ask the operators of the deployment
for a managed token and switch. Switching is a configuration change for a
service that already sends a bearer token: the header stays the same and only
the value changes. A bastion client has to move its credential from the query
string to the header.

**A client that has switched must stop sending `secret`.** The API ignores it
once a `fabt_` token is in the header, but the value is still written to the
access log with every request, and the deployment records that it was sent.
The old credentials cannot be retired while any client still sends them.

## For operators

This section is for the people who run a Core API deployment.

The token endpoints are under `/admin/service-tokens`. They accept a **person's
own credential only**: a login session cookie or a personal API token, belonging
to a facility operator. Every service token is refused there with a `403`,
whatever its class, so a token can never mint, rotate or revoke tokens. Run
these calls as yourself, not from a script that holds a service token.

| request | what it does |
|---|---|
| `GET /admin/service-tokens` | list tokens (paginated with `offset` and `limit`) |
| `POST /admin/service-tokens` | create a token; the full token is in this response only |
| `GET /admin/service-tokens/{uuid}` | one token's record |
| `POST /admin/service-tokens/{uuid}/rotate` | replace the credential, and optionally set a new expiry |
| `POST /admin/service-tokens/{uuid}/revoke` | end the token for good |

No response ever contains the stored hash. A record shows `name`,
`token_class`, `token_id`, `allowed_operations`, `expires_on`, `last_used_at`
(updated at most once an hour by default), `revoked_at` and who created or
revoked it. The record's `uuid` identifies the token in the audit log and stays
the same across rotations; the `token_id` changes with each rotation.

### Creating a token

```bash
curl -sS -X POST "https://<core-api-host>/admin/service-tokens" \
  -H "Authorization: Bearer $MY_PERSONAL_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
        "name": "example-poller",
        "token_class": "services",
        "allowed_operations": ["quotas_get", "quotas_uuid_get"],
        "expires_on": "<RFC 3339 date-time, see below>"
      }'
```

- `name` (required) is a label for people. It is not checked for uniqueness,
  so choose one that tells two tokens apart.
- `token_class` (required) is one of `readonly`, `services`,
  `storage_operator`, `bastion`.
- `allowed_operations` (optional) narrows the token to the listed
  operationIds. Each entry must be an operationId that exists **and** that the
  token's class is granted. Anything else is refused with a `400` that names
  the offending entries, and no token is created. For the `bastion` class the
  only entry that passes is `bastionkeys_get`. **Omit the property** to give
  the token everything its class is granted; an empty list or an explicit
  `null` is refused. The list is checked at creation only, and it cannot be
  changed afterwards: to change it, create a new token and revoke the old one.
- `expires_on` (optional) is when the token stops authenticating. Omit it and
  the token never expires, which also means no expiry warning will ever be
  raised for it.

The response carries the full token in `results[0].token`. Store it in your
secret store immediately, and record the token's `uuid` beside it. It is not
shown again.

### The expiry rule

`expires_on` is checked the same way at creation and at rotation:

- It is a **strict RFC 3339 date-time with an explicit offset or `Z`**:
  `YYYY-MM-DDThh:mm:ss`, an optional fraction, then `Z`, `+hh:mm` or `-hh:mm`.
  For example `2030-01-31T00:00:00Z` or `2030-01-31T00:00:00-05:00`. A date
  without a time, a time without an offset, or any looser form is refused.
- It must be **in the future**.
- It must be **no more than 730 days ahead**.

Both limits are measured on the database's clock. A value that fails any of
these is a `400`, and nothing is created or rotated. The value is stored in
UTC.

### Renewing: rotate with a new `expires_on`

```bash
curl -sS -X POST "https://<core-api-host>/admin/service-tokens/<uuid>/rotate" \
  -H "Authorization: Bearer $MY_PERSONAL_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"expires_on": "<RFC 3339 date-time>"}'
```

One call replaces the credential and stores the new expiry together. The
response carries the new full token, once. The previous credential stops
verifying immediately, so arrange the handover with the token's owner first.

- **The `Content-Type: application/json` header is required when a body is
  sent.** A body with any other content type, or none, is refused with a `415`
  and nothing is rotated. Note that `curl -d` on its own sends a form, not
  JSON. A JSON body that is not an object (`null`, a list, a bare value, or
  text that does not parse) is a `400`, and again nothing is rotated.
- The body may contain `expires_on` and nothing else. An explicit `null` is
  refused.
- **A rotate with no body, or without `expires_on`, replaces the credential and
  leaves the expiry as it was.** On its own it does not renew anything.
- A token that has already expired can be renewed this way, as long as it has
  not been revoked. A revoked token cannot be rotated.
- Rotation keeps the token's `uuid`, `name`, class and `allowed_operations`. It
  clears `last_used_at`.

### Expiry signals

Nothing tells a consumer that its token is about to expire; the first sign on
their side is a 401. Two read-only signals exist for operators.

**`GET /admin/worker/health`** (a facility operator, or a `services` token)
includes a `service_tokens` object with three counts:

| field | counts |
|---|---|
| `expiring_within_30_days` | live tokens whose `expires_on` is less than 30 days away |
| `expiring_within_60_days` | live tokens less than 60 days away. Cumulative: it includes the 30-day ones |
| `expired_unrevoked` | tokens past their `expires_on` that were never revoked. Their consumers are getting 401 now |

"Live" means not revoked and not yet expired. A token with no `expires_on` is
in none of the three. The counts do not change the response status; something
has to read them.

**`scripts/tier-sweep.sh`** is the read-only health sweep the maintainers run
against their own deployments. It is operations tooling and is not part of the
published tree; the rule it applies is the one to reproduce in whatever
monitoring you use. It names each token by `name` and `uuid`, never by token id
or hash:

- a live token less than **30 days** from expiry is a finding;
- a live token less than **60 days** from expiry is a note;
- a token that **expired without being revoked** is a finding for 30 days after
  its expiry and a note after that, until it is revoked;
- a live token with **no expiry** is a note, because nothing can ever warn
  about it.

These comparisons use the database's clock, while a request is checked against
the application host's clock, so right at the expiry instant the two can
disagree by the difference between those clocks.

### What the logs record

Each accepted request writes one line to the metrics log, and no line ever
contains a token or a secret:

```
AUTHN managed-token accepted: class=<class> uuid=<token uuid> ip=<ip> path=<path>
AUTHN static-token accepted: class=<class> ip=<ip> path=<path>
AUTHN bastion accepted: transport=managed uuid=<token uuid> query_secret=present|absent ip=<ip> path=/bastionkeys
AUTHN bastion accepted: transport=query ip=<ip> path=/bastionkeys
```

`static-token` and `transport=query` are the deprecated credentials.
`query_secret=present` means a client sent a managed token **and** a `secret`
parameter: it has switched, but is still writing the old secret to the access
log.

A rejected managed token writes its reason and the public token id:

```
AUTHN managed-token rejected: reason=<reason> token_id=<token id> path=<path>
```

The reasons are `malformed`, `unknown`, `hash-mismatch`, `revoked`, `expired`,
`op-<operationId>-not-allowed`, `class-<class>-not-bearer`,
`class-<class>-not-bastion`, `bastion-token-off-operation`,
`invalid-allowed-operations` and `scoped-op-unresolved`. This is where to look
when a consumer reports a 401.
