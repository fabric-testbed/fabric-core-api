# SSH Keys

Allow authenticated users to create or upload public SSH keys in core-api

- Accepted key types are RSA and ECDSA
- Only **public** keys are stored in core-api
- Generated **private** key data is displayed to the user once and then is destroyed
- Each key is of type `sliver` or `bastion`

Allow bastion hosts to retrieve `active`, `deactivated`, or `expired` bastion keys

- Authenticated with a managed service token of class `bastion`, sent as `Authorization: Bearer fabt_...` (see [service tokens](./service-tokens.md)). The older shared secret in the query string still works, is **deprecated**, and will be removed
- Response based on `since_date`, evaluated as UTC

## API Endpoints

FABRIC Public SSH Keys

### `/bastionkeys`

- GET - retrieve list of public bastion keys that have been created or deactivated since a specific date/time
  - auth (preferred): header `Authorization: Bearer fabt_...` - a managed service token of class `bastion`. The header must have exactly that form and capitalisation
  - param: `secret` - optional, **deprecated** - the legacy shared secret between bastion hosts and core-api; not considered when a `fabt_` bearer is presented, so a rejected token is a `401` even beside a correct secret. Clients that send a token should stop sending `secret`
  - param: `since_date` - required Date/Time, e.g. `2023-01-01 16:20:15+00:00`; a value without a UTC offset is read as UTC
  - authz: a valid `bastion` token, or the shared secret; a request with neither is a `401`. A `401` is a failure, never an empty list of keys
  - a missing `since_date` is a `400`, whatever credential is sent
  - rate limited: a `429` means retry later (see [service tokens](./service-tokens.md))
  - response type: singleton `bastionkeys`

### `/sshkeys`

- GET - retrieve list of SSH keys for one person
  - param: `person_uuid` - required - uuid of person to search by
  - authz: open to all active authenticated users; another person's keys are returned only if that person has chosen to show them or shares the caller's project, otherwise `results` is empty
  - response type: singleton `sshkeys`
- POST - create a new SSH public/private key pair
  - authz: open to all active authenticated users, up to the per-type key limit
  - response type: singleton `sshkeys.keypair`
- PUT - add an existing SSH public key
  - authz: open to all active authenticated users, up to the per-type key limit
  - a key that cannot be accepted is a `400`; a key the user already has (same fingerprint) is a `409`
  - response type: 200 OK as `no_content`

### `/sshkeys/{uuid}`

- GET - retrieve details about a single SSH key
  - authz: open to all active authenticated users; a `bastion` key is returned only to its owner
  - response type: singleton `sshkeys.details`
- DELETE - remove an existing SSH key
  - authz: the key's owner only
  - response type: 200 OK as `no_content`

## Response and Request formats

### GET response - bastionkeys

```
{
    "gecos": "<string>",
    "login": "<string>",
    "public_openssh": "<string>",
    "status": "<string>"          <-- "active", "deactivated", "expired"
}
```

### GET response - sshkeys - list and detail

```
{
    "comment": "<string>",
    "created_on": "<string>",
    "deactivated_on": "<string>",
    "deactivated_reason": "<string>",
    "description": "<string>",
    "expires_on": "<string>",
    "fabric_key_type": "<string>", <-- "sliver", "bastion"
    "fingerprint": "<string>",
    "public_key": "<string>",
    "ssh_key_type": "<string>",
    "uuid": "<string>"
}
```

### GET response - sshkeys - response from POST

The response following a successful POST call will contain both the **public** and **private** keys of the newly created SSH key pair. 

- This is the only time that the **private** key will be shown
- **private** keys are not saved within core-api

```json
{
    "private_openssh": "<string>",
    "public_openssh": "<string>"
}
```

### POST request - sshkeys

```
{
    "comment": "<string>",     <-- required - 5-100 chars, regex pattern: '^[\w\-.@()]+$'
    "description": "<string>", <-- required - 5-255 chars, regex pattern: '^[\w\s\-.,@(')/]+$'
    "keytype": "<string>",     <-- required - "sliver", "bastion"
    "store_pubkey": <boolean>  <-- optional - default true
}
```

### PUT request - sshkeys

```
{
    "description": "<string>",   <-- required - 5-255 chars, regex pattern: '^[\w\s\-.,@(')/]+$'
    "keytype": "<string>",       <-- required - "sliver", "bastion"
    "public_openssh": "<string>" <-- required - one public key line of type RSA or ECDSA
}
```
