"""W1c — pins on the edge rate-limit configuration.

The limits live in `nginx/default.conf.template`, outside the Python runtime,
so nothing in the test suite would otherwise notice if a zone were dropped, a
key changed, or a secret pulled into a map. These are the same class of pin the
CORS allowlist already carries in `test_token_cors_hardening.py`.

Three invariants, each of which cost something to establish:

1. **The key is the token_id, never the secret.** Managed tokens are
   `fabt_<token_id>_<secret>`; only the 16-hex id is public. A map that
   captured more would put credentials in nginx's shared-memory zone and in
   every "limiting requests" log line.

2. **No zone is keyed by client address.** ~29% of production traffic reaches
   nginx with its address replaced by the docker bridge gateway, because the
   compose network is IPv4-only while ports publish on both stacks, so every
   IPv6 client is served through the userland proxy. A per-IP zone would put
   all of them in one bucket, where one noisy caller 429s everyone else. This
   pin holds until the network is dual-stacked; deleting it is the deliberate
   act of saying that was fixed.

   The companion pin is that no Docker-assigned address is hard-coded in the
   config. The compose network pins no subnet, so Docker allocates one from
   its default pool: the gateway renumbers whenever the network is recreated,
   and a literal that was correct on the day it was written fails silently
   later — a `set_real_ip_from` or allowlist pointing at a stale address just
   stops matching.

3. **Exceeding a limit returns 429 and is logged.** nginx defaults to 503,
   which reads as "server broken" to a caller and to monitoring; and since
   nginx has no audit-only mode for `limit_req`, the log line is the only way
   to watch a limit before tightening it.
"""

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
TEMPLATE = REPO_ROOT / "nginx" / "default.conf.template"


def _template():
    return TEMPLATE.read_text()


def _zone_directives():
    """Every `limit_req_zone` line, comments stripped."""
    lines = []
    for raw in _template().splitlines():
        code = raw.split("#", 1)[0].strip()
        if code.startswith("limit_req_zone"):
            lines.append(code)
    return lines


def test_token_and_bastion_zones_are_defined():
    zones = " ".join(_zone_directives())
    assert "zone=fabt_token:" in zones, "managed-token rate-limit zone is missing"
    assert "zone=bastion_path:" in zones, "bastion-path rate-limit zone is missing"


def test_zones_are_applied_to_the_api_location():
    code = "\n".join(raw.split("#", 1)[0] for raw in _template().splitlines())
    applied = re.findall(r"limit_req\s+zone=(\w+)", code)
    assert "fabt_token" in applied, "fabt_token zone is defined but never applied"
    assert "bastion_path" in applied, "bastion_path zone is defined but never applied"


def _map_body(header_fragment):
    """Lines of a map block, found by its header and closed on a bare `}`.

    Brace-matching by hand rather than a regex: the token pattern contains
    `{16}`, and a non-greedy `\{(.+?)\}` closes on that instead of the block.
    """
    body, inside = [], False
    for raw in _template().splitlines():
        if header_fragment in raw:
            inside = True
            continue
        if inside:
            if raw.strip() == "}":
                break
            body.append(raw)
    assert inside, "no map block found for %r" % header_fragment
    return "\n".join(body)


def test_token_key_captures_only_the_public_token_id():
    """The map may see the whole Authorization header; it may keep only the id."""
    body = _map_body("map $http_authorization $limit_token_id")
    # The capture group must be bounded to the 16-hex token_id. A greedy or
    # open-ended capture would pull the secret in with it.
    assert "[0-9a-f]{16}" in body, (
        "the token_id capture must be bounded to 16 hex characters: %r" % body
    )
    for pattern in ("(.*)", "(.+)", "[^ ]+)", "\\S+)"):
        assert pattern not in body, (
            "open-ended capture %r in the token map would key on the secret" % pattern
        )


def test_no_zone_is_keyed_by_client_address():
    """Until the compose network is dual-stacked, per-IP zones are wrong.

    See the module docstring: IPv6 clients all arrive as the bridge gateway, so
    an address-keyed zone is a shared bucket wearing a per-client label.
    """
    for directive in _zone_directives():
        assert "$binary_remote_addr" not in directive, (
            "per-IP rate-limit zone found (%r) -- 29%% of production traffic "
            "arrives from the docker bridge gateway, so this bucket is shared "
            "across every IPv6 client. Dual-stack the compose network first, "
            "then remove this pin deliberately." % directive
        )
        assert "$remote_addr" not in directive, (
            "per-IP rate-limit zone found (%r) -- see the bridge-gateway note"
            % directive
        )


def test_no_docker_assigned_address_is_hard_coded():
    """Docker's bridge addresses renumber; config must never bake one in.

    `core-api` declares no subnet, so Docker picks one from its default pool
    (172.17/16 upward, then 192.168.x) and the choice shifts as networks are
    created and destroyed. Anything written against today's value — a
    `set_real_ip_from`, an allowlist, a `deny`/`allow` — silently stops
    matching after the next `docker compose down && up` that recreates the
    network, and a rule that no longer matches fails open without a sound.

    Real client addresses (a portal host, a bastion host) are fine to pin; this
    only forbids the Docker-pool ranges, which are never a stable identity.
    """
    offenders = []
    for lineno, raw in enumerate(_template().splitlines(), start=1):
        code = raw.split("#", 1)[0]
        for match in re.finditer(r"\b(172\.(1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}\b", code):
            offenders.append("line %d: %s" % (lineno, match.group(0)))
    assert not offenders, (
        "Docker-pool address hard-coded in the nginx config: %s. These renumber "
        "when the network is recreated -- detect the gateway at run time "
        "(scripts/measure-request-rates.sh) or pin an explicit subnet in "
        "docker-compose.yml.template first." % "; ".join(offenders)
    )


def test_exceeding_a_limit_is_a_429_and_is_logged():
    code = "\n".join(raw.split("#", 1)[0] for raw in _template().splitlines())
    assert re.search(r"limit_req_status\s+429\s*;", code), (
        "limit_req_status must be 429 -- nginx defaults to 503, which reads as "
        "a server fault to callers and to monitoring"
    )
    assert re.search(r"limit_req_log_level\s+\w+\s*;", code), (
        "limit_req_log_level must be set explicitly: the log line is the only "
        "way to watch a limit before tightening it (there is no dry-run mode)"
    )


def test_measurement_script_ships_with_the_config():
    """Re-tuning must not require re-deriving how the numbers were measured."""
    script = REPO_ROOT / "scripts" / "measure-request-rates.sh"
    assert script.exists(), "scripts/measure-request-rates.sh is missing"
    text = script.read_text()
    assert "peak/s" in text and "mean/s" in text, (
        "the script must report both the burst input (peak/s) and the rate "
        "input (mean/s)"
    )


def test_template_documents_how_to_tune_without_a_deploy():
    """The reload path is the whole reason generous initial values are safe."""
    template = _template()
    assert "nginx -s reload" in template, (
        "the template must state that rates are tunable by editing the "
        "bind-mounted file and reloading -- no rebuild, no redeploy"
    )
    assert "measure-request-rates.sh" in template, (
        "the template must point at the measurement script it was derived from"
    )


# --- W19 / #375: header limits for larger (ML-DSA) bearer tokens -------------


def test_header_buffers_are_32k_at_http_level():
    """`large_client_header_buffers 4 32k` sits at http level, outside any server.

    nginx's default is 4 x 8k, so a single header line over 8 KB is a 400 before
    the application sees it; an ML-DSA-65 token is about 4 KB larger than RS256.
    A server-level value would be overridden on a default server, so the pin
    requires the directive at brace depth 0 of this http-included file.
    """
    depth = 0
    found = []
    for raw in _template().splitlines():
        code = raw.split("#", 1)[0].strip()
        if code.startswith("large_client_header_buffers"):
            found.append((depth, code))
        depth += code.count("{") - code.count("}")
    assert found == [(0, "large_client_header_buffers 4 32k;")]


def test_no_server_block_narrows_the_header_limits():
    text = "\n".join(line.split("#", 1)[0] for line in _template().splitlines())
    assert "client_header_buffer_size" not in text
    assert "http2_max_field_size" not in text
    assert "http2_max_header_size" not in text


def test_uvicorn_h11_limit_matches_the_nginx_value():
    entrypoint = (REPO_ROOT / "docker-entrypoint.sh").read_text()
    assert "--h11-max-incomplete-event-size 32768" in entrypoint
    # uWSGI was already at the same value
    assert re.search(r"^buffer-size\s*=\s*32768\s*$", (REPO_ROOT / "server" / "core-api.ini").read_text(), re.M)
