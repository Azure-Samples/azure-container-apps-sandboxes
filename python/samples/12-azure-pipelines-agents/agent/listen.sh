#!/usr/bin/env bash
set -euo pipefail
umask 077
[[ $(id -u) == 0 && -f /root/azp-registered ]]
# Atomic single-use guard; never run a second listener even on controller retry.
# This protects against controller retries, not against hostile jobs: job code runs as azp, which owns
# /opt/azp and the agent credentials, and could start its own listener. Use for trusted jobs only.
mkdir /root/azp-listener-started
cd /opt/azp
# The sandbox egress proxy inspects TLS (trafficInspection=Full). OpenSSL-based tools (.NET, git,
# curl) use the system trust store; Node.js (pipeline task handlers, npm) only uses its bundled CAs
# unless NODE_EXTRA_CA_CERTS is set. Point Node/Python at the system bundle so tasks trust the proxy.
ca_bundle=${SSL_CERT_FILE:-/etc/ssl/certs/ca-certificates.crt}
[[ -s "$ca_bundle" ]]
set +e
runuser -u azp -- env -i HOME=/home/azp USER=azp LOGNAME=azp \
 PATH=/usr/local/bin:/usr/bin:/bin:/usr/share/dotnet \
 VSO_AGENT_IGNORE=VSTS_AGENT_INPUT_TOKEN,AZP_TOKEN \
 SSL_CERT_FILE="$ca_bundle" NODE_EXTRA_CA_CERTS="$ca_bundle" \
 REQUESTS_CA_BUNDLE="$ca_bundle" \
 ./run.sh --once
rc=$?
printf '%s\n' "$rc" >/root/azp-listener-exit
exit "$rc"
