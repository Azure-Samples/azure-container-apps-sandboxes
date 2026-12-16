#!/usr/bin/env bash
set -euo pipefail
umask 077
[[ $(id -u) == 0 ]]
# Only one registration attempt per sandbox. Never reconfigure an existing worker.
mkdir /root/azp-registration-started
IFS= read -r url
IFS= read -r pool
IFS= read -r name
IFS= read -r token
[[ -n "$token" && "$url" == https://dev.azure.com/* ]]
cd /opt/azp
# Pass the PAT only to the short-lived configuration process, not to the listener.
# Configuration output is deliberately kept out of controller logs.
runuser -u azp -- env -i HOME=/home/azp USER=azp LOGNAME=azp \
 PATH=/usr/local/bin:/usr/bin:/bin:/usr/share/dotnet \
 VSO_AGENT_IGNORE=VSTS_AGENT_INPUT_TOKEN,AZP_TOKEN \
 VSTS_AGENT_INPUT_TOKEN="$token" \
 ./config.sh --unattended --url "$url" --auth PAT --pool "$pool" \
 --agent "$name" --work _work --acceptTeeEula >/root/azp-registration.log 2>&1
unset token
# Discard registration diagnostics before any repository code starts.
rm -f /root/azp-registration.log
rm -rf /opt/azp/_diag
# Agent's own listener credentials are required for Azure DevOps; not a registration PAT.
touch /root/azp-registered
