FROM node:24-bookworm-slim AS node
FROM mcr.microsoft.com/dotnet/sdk:10.0-noble
USER root
ARG AGENT_VERSION=5.283.0
ARG AGENT_SHA256=2316fd12fb8743a72a6ff68e5bf5a1b28dec7e155806818196c18900c05c4e03
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git jq unzip zip tar gzip procps util-linux python3 wget gnupg \
    && wget -q https://packages.microsoft.com/config/ubuntu/24.04/packages-microsoft-prod.deb -O /tmp/ms.deb \
    && dpkg -i /tmp/ms.deb && rm /tmp/ms.deb \
    && apt-get update && apt-get install -y --no-install-recommends powershell \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -sf ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
 && useradd -m -s /bin/bash azp && mkdir -p /opt/azp \
 && curl -fsSL "https://download.agent.dev.azure.com/agent/${AGENT_VERSION}/vsts-agent-linux-x64-${AGENT_VERSION}.tar.gz" -o /tmp/agent.tgz \
 && echo "${AGENT_SHA256}  /tmp/agent.tgz" | sha256sum -c - \
 && tar -xzf /tmp/agent.tgz -C /opt/azp && rm /tmp/agent.tgz \
 && /opt/azp/bin/installdependencies.sh && chown -R azp:azp /opt/azp \
 && rm -rf /var/lib/apt/lists/*
COPY register.sh /usr/local/bin/azp-register
COPY listen.sh /usr/local/bin/azp-listen
RUN chmod 0755 /usr/local/bin/azp-register /usr/local/bin/azp-listen
# No credentials, source, agent registration or sudo access baked into image.
ENTRYPOINT []
CMD ["/bin/sleep", "infinity"]
