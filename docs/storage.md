# Storage

Allow core-api to store information about allocated storage volumes. Volumes are created on specific sites for specific projects. Any user in the project should be able to see available volumes and use them. Volumes have a size and an expiration date.

Requests for storage are handled via Jira tickets, using which the operations team can create the required volumes at each site. For a given request all volumes across indicated sites have the same name and size.

## API Endpoints

FABRIC Storage Allocations

### `/storage`

- GET - retrieve list of storage allocations
  - param: `project_uuid` - optional search by project UUID
  - param: `offset` - number of items to skip before starting to collect the result set
  - param: `limit` - maximum number of results to return per page (1 or more)
  - authz: `facility-operators` can list all storage allocations
  - authz: all others can list storage allocations associated to projects they are creator/owner/member of
  - response type: paginated `storage`
- POST - create a new storage allocation
  - data: `expires_on` as string (required)
  - data: `project_uuid` as string (required)
  - data: `requested_by_uuid` as string (required)
  - data: `site_list` as array of string (optional)
  - data: `volume_name` as string (required)
  - data: `volume_size_gb` as integer (optional)
  - authz: `facility-operators` - only role allowed to create storage
  - authz: `Authorization: Bearer $TOKEN` in the request header
  - response type: singleton `storage.details`

### `/storage/sites`

- GET - retrieve list of valid FABRIC site short-names
  - param: `search` - optional text search, 3 or more characters
  - authz: open to all authenticated users
  - response type: singleton `fabric.sites`

### `/storage/{uuid}`

- GET - retrieve details about a single storage allocation
  - authz: `facility-operators` see all storage allocations
  - authz: `Authorization: Bearer $TOKEN` in the request header
  - authz: all others see storage allocations associated to projects they are creator/owner/member of
  - response type: singleton `storage.details`
- PATCH - update an existing storage allocation
  - data: `active` as boolean (optional)
  - data: `expires_on` as string (optional) — **must not exceed the parent project's `expires_on`** (returns `400` otherwise; introduced in v1.10.0)
  - data: `site_list` as array of string (optional)
  - data: `volume_name` as string (optional)
  - data: `volume_size_gb` as integer (optional)
  - authz: `facility-operators` - only role allowed to update storage
  - authz: `Authorization: Bearer $TOKEN` in the request header
  - response type: 200 OK as `204 no content`
- DELETE - remove an existing storage allocation
  - authz: `facility-operators` - only role allowed to delete storage
  - authz: `Authorization: Bearer $TOKEN` in the request header
  - response type: 200 OK as `204 no content`

## Response and Request formats

### GET response as list or detail

```
{ 
    "active": <boolean>,
    "created_on": "<string>",
    "expires_on": "<string>",
    "project_name": "<string>",
    "project_uuid": "<string>",
    "requested_by_uuid": "<string>",
    "site_list": [ ... ],
    "uuid": "<string>",
    "volume_name": "<string>", 
    "volume_size_gb": <integer>
}
```

### GET response as part of /projects/{uuid}

```
project_storage: [
    { 
        "active": <boolean>,
        "expires_on": "<string>",
        "site_list": [ "<string>", ... ],
        "uuid": "<string>",
        "volume_name": "<string>", 
        "volume_size_gb": <integer>
    },
    ...
]
```

### POST request body

```
{ 
    "expires_on": "<string>",        <-- required - Date/Time
    "project_uuid": "<string>",      <-- required - Project UUID
    "requested_by_uuid": "<string>", <-- required - Person UUID
    "site_list": [ ... ],            <-- optional - array of sites as string
    "volume_name": "<string>",       <-- required - min 5 chars
    "volume_size_gb": <integer>      <-- optional - integer only
}
```

Valid storage `site_list` sites:

```json
"sites": [
    "AMST",
    "ATLA",
    "BRIST",
    "CERN",
    "CLEM",
    "DALL",
    "FIU",
    "GATECH",
    "GPN",
    "HAWI",
    "INDI",
    "KANS",
    "LBNL",
    "LOSA",
    "MASS",
    "MAX",
    "MICH",
    "NCSA",
    "NEWY",
    "PRIN",
    "PSC",
    "RENC",
    "RUTG",
    "SALT",
    "SEAT",
    "SRI",
    "STAR",
    "TACC",
    "TOKY",
    "UCSD",
    "UKY",
    "UTAH",
    "WASH"
]
```

### PATCH request body

```
{ 
    "active": <boolean>,        <-- optional
    "expires_on": "<string>",   <-- optional
    "site_list": [ ... ],       <-- optional - array of sites as string
    "volume_name": "<string>",  <-- optional
    "volume_size_gb": <integer> <-- optional
}
```

## Authorization Bearer Token

To enable programmatic storage provisioning (the Ansible role `update_volume_listing`, run per ticket by an operator) a Bearer token in the request header is allowed as a valid means of authorization. For example.

```sh
curl -X 'POST' ${API_URL}'/storage' \
  -H 'Authorization: Bearer '${TOKEN} \
  -H 'Accept: application/json' \
  -H 'Content-Type: application/json' \
  -d ${data}
```

The following endpoints accept Bearer Tokens:

- POST `/storage`
- GET `/storage/{uuid}`
- PATCH `/storage/{uuid}`
- DELETE `/storage/{uuid}`

The provisioning credential is a `storage_operator` class token (W1b). It authorizes as the
credential itself — it does not resolve to, or inherit the privileges of, any facility operator —
and is granted exactly five operations: `people_get` (exact-match lookup only, used to resolve a
requester's email to a uuid), `storage_get`, `storage_post`, `storage_uuid_patch`, and
`storage_uuid_delete`. Allocations it creates are attributed to the token's own uuid rather than to
a person; a token minted before managed tokens existed (the `ANSIBLE_AUTHORIZATION_TOKEN` env
fallback) has no uuid to record, and its writes appear in the metrics log as
`by tok:env-storage-operator`.
