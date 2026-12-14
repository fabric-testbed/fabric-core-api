#!/usr/bin/env bash
#
# measure-request-rates.sh — what the edge rate limits (W1c) must not throttle.
#
# nginx has no audit-only mode for limit_req: whatever you configure, enforces.
# So the procedure is measure → set generously → watch → tighten, and this
# script is the measure and the re-measure. Run it before changing any rate in
# nginx/default.conf, and after, to confirm the new ceiling still clears real
# traffic.
#
# It reads the nginx access log (stdout of the api-nginx container) and reports,
# per client and per path class:
#
#   requests   total in the retained window
#   peak/s     the largest number of requests in any single second — this is
#              the number a `burst` has to absorb, NOT the mean
#   mean/s     requests / window, i.e. what `rate` has to clear with headroom
#   4xx/5xx    error count, to separate real consumers from scanners
#
# It also reports the share of traffic arriving from a docker bridge gateway.
# Those are IPv6 clients whose address was replaced by the userland proxy
# (see the W1c comment block in nginx/default.conf.template) — any per-IP limit
# would treat all of them as one caller, so that percentage is the size of the
# blind spot.
#
# The gateway address is DETECTED, never assumed. Docker allocates the compose
# network's subnet from its default pool (the core-api network pins none), so
# the address changes whenever the network is recreated and drifts as other
# networks take pool slots. A hard-coded literal would silently report 0% blind
# traffic after a renumber — which reads as "the problem went away". Pass
# --gateway to override when docker is not reachable (e.g. --stdin).
#
# Usage:
#   scripts/measure-request-rates.sh                      # local docker stack
#   scripts/measure-request-rates.sh --host fabric-uis    # a deployed tier
#   scripts/measure-request-rates.sh --since 6h           # narrow the window
#   docker logs api-nginx 2>&1 | scripts/measure-request-rates.sh --stdin
#
# Read-only: it runs `docker logs` and nothing else. Retention is whatever the
# container has held since it was last recreated, so a recent deploy shortens
# the window — the header says how much it actually covered.
#
set -euo pipefail

HOST=""
SINCE=""
FROM_STDIN=0
CONTAINER="api-nginx"
GATEWAYS=""

usage() { sed -n '2,36p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

while [ $# -gt 0 ]; do
    case "$1" in
        --host)      HOST="${2:?--host needs an ssh target}"; shift 2 ;;
        --since)     SINCE="${2:?--since needs a duration, e.g. 6h}"; shift 2 ;;
        --container) CONTAINER="${2:?--container needs a name}"; shift 2 ;;
        --stdin)     FROM_STDIN=1; shift ;;
        --gateway)   GATEWAYS="${2:?--gateway needs one or more addresses}"; shift 2 ;;
        -h|--help)   usage 0 ;;
        *)           echo "unknown argument: $1" >&2; usage 1 ;;
    esac
done

docker_cmd() {
    if [ -n "$HOST" ]; then
        # shellcheck disable=SC2029  # deliberate client-side expansion
        ssh -o BatchMode=yes "$HOST" "sudo -n -iu nrig-service docker $1" 2>/dev/null
    else
        # shellcheck disable=SC2086
        docker $1 2>/dev/null
    fi
}

detect_gateways() {
    docker_cmd "inspect -f '{{range .NetworkSettings.Networks}}{{.Gateway}} {{end}}' $CONTAINER" \
        | tr -s ' ' '\n' | grep -E '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' | sort -u | tr '\n' ' '
}

if [ -z "$GATEWAYS" ]; then
    GATEWAYS="$(detect_gateways || true)"
fi

since_arg=""
[ -n "$SINCE" ] && since_arg="--since $SINCE"

read_log() {
    if [ "$FROM_STDIN" -eq 1 ]; then
        cat
    elif [ -n "$HOST" ]; then
        # shellcheck disable=SC2029  # deliberate client-side expansion
        ssh -o BatchMode=yes "$HOST" \
            "sudo -n -iu nrig-service docker logs $since_arg $CONTAINER 2>&1"
    else
        docker logs $since_arg "$CONTAINER" 2>&1
    fi
}

# awk tags each output row so the shell can sort the two tables independently;
# piping straight into sort inside awk interleaves buffered subprocess output
# with awk's own stdout and scrambles the layout.
rows="$(read_log | awk -v gateways="$GATEWAYS" '
  BEGIN { ngw = split(gateways, gwlist, " "); for (g = 1; g <= ngw; g++) isgw[gwlist[g]] = 1 }
  # combined log format: IP - - [dd/Mon/yyyy:HH:MM:SS +0000] "METHOD /path HTTP/1.1" status ...
  # (core_api_timed, 16b, appends a trailing rt=$request_time — invisible
  #  here: every field below is read left-anchored)
  $1 ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/ {
    ip=$1; stamp=substr($4,2); path=$7; st=$9;

    cls="other";
         if (path ~ /^\/bastionkeys/) cls="bastionkeys";
    else if (path ~ /^\/quotas/)      cls="quotas";
    else if (path ~ /^\/storage/)     cls="storage";
    else if (path ~ /^\/people/)      cls="people";
    else if (path ~ /^\/projects/)    cls="projects";
    else if (path ~ /^\/(version|whoami|check-cookie)/) cls="meta";

    n++;
    if (first == "") first = stamp;
    last = stamp;
    if (ip in isgw) gw++;

    ipn[ip]++;  if (++ipsec[ip, stamp]  > ipmax[ip])  ipmax[ip]  = ipsec[ip, stamp];
    cln[cls]++; if (++clsec[cls, stamp] > clmax[cls]) clmax[cls] = clsec[cls, stamp];
    if (st ~ /^[45]/) { iperr[ip]++; clerr[cls]++ }
    seen[stamp] = 1;
  }
  END {
    if (n == 0) { print "ERR no access-log lines found (wrong container, or logs rotated?)"; exit 1 }
    for (t in seen) span++;             # distinct seconds observed, not wall clock
    printf "HDR window : %s .. %s\n", first, last;
    printf "HDR volume : %d requests over %d distinct seconds\n", n, span;
    if (ngw == 0) {
      printf "HDR blind  : NOT MEASURED -- no bridge gateway detected (docker unreachable?).\n";
      printf "HDR          Pass --gateway <addr> to measure the share of traffic that\n";
      printf "HDR          arrives with its client address replaced.\n";
    } else {
      printf "HDR blind  : %d requests (%.1f%%) came from a docker bridge gateway (%s) --\n", gw+0, 100*(gw+0)/n, gateways;
      printf "HDR          IPv6 clients whose address the userland proxy replaced, so a\n";
      printf "HDR          per-IP limit would treat every one of them as ONE caller.\n";
      printf "HDR          NOTE: this address is Docker-assigned and changes when the\n";
      printf "HDR          network is recreated -- it is detected per run, never assumed.\n";
    }
    for (c in cln) printf "CLS %-14s %10d %8d %9.3f %9d\n", c, cln[c], clmax[c], cln[c]/span, clerr[c]+0;
    for (i in ipn) printf "IPR %-20s %10d %8d %9.3f %9d\n", i, ipn[i], ipmax[i], ipn[i]/span, iperr[i]+0;
  }')"

if printf '%s\n' "$rows" | grep -q '^ERR '; then
    printf '%s\n' "$rows" | sed 's/^ERR //'
    exit 1
fi

printf '%s\n' "$rows" | sed -n 's/^HDR //p'
printf '\n%-14s %10s %8s %9s %9s\n' "path-class" "requests" "peak/s" "mean/s" "4xx/5xx"
printf '%s\n' "$rows" | sed -n 's/^CLS //p' | sort -k2 -nr
printf '\n%-20s %10s %8s %9s %9s\n' "client-ip" "requests" "peak/s" "mean/s" "4xx/5xx"
printf '%s\n' "$rows" | sed -n 's/^IPR //p' | sort -k2 -nr

cat <<'NOTE'

Reading this against nginx/default.conf:
  rate   must clear the busiest legitimate mean/s with room for growth
  burst  must absorb the busiest legitimate peak/s (that is a one-second spike,
         and nodelay serves it immediately rather than queueing)
Scanners show up as high peak/s with a high 4xx count - they are the traffic a
limit should catch, and they are the reason the two numbers are set apart.
NOTE
