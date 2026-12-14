# Security Policy

## Reporting a vulnerability

Please report security issues privately through GitHub's
[private vulnerability reporting](https://github.com/fabric-testbed/fabric-core-api/security/advisories/new)
on this repository. Do not open a public issue, pull request or discussion for a
suspected vulnerability.

A useful report includes:

- the release tag or commit you examined
- the affected endpoint, decorator or module
- steps to reproduce, or a minimal harness
- what you verified and what you could not verify (for example, whether you
  tested against a live deployment)

Please test only against your own deployment. Do not probe FABRIC's hosted
services.

We will acknowledge the report, tell you whether the issue affects the
currently supported release and what FABRIC runs in production, and credit you
in the advisory unless you ask us not to.

## Supported versions

| Version                 | Supported                                      |
|-------------------------|------------------------------------------------|
| 2.0.0 pre-releases      | Yes: the latest `2.0.0-beta.N` / `-rc.N` tag    |
| 1.11.x and earlier      | No: end of life, no further releases           |

FABRIC's own deployments run the 2.x line. A report against 1.11.x is still
welcome. We will check whether 2.x is affected, but 1.11.x will not receive a
fix release.
