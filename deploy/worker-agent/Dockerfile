# Argus worker agent image (docs/specs/native-worker.spec.md 3.2): a standalone, Argus-owned
# task container built from node:22-trixie-slim with no NanoClaw checkout, clone or patch. Nothing
# uses it yet (the native worker is Phase 3). Build with deploy/worker-agent/build.sh, which stages
# the context (packages/worker-tools/ plus the reused install scripts) flat, like the tools layer.
FROM node:22-trixie-slim
USER root
ARG ARGUS_DSH_ENABLED=false
ARG CLAUDE_CODE_VERSION
ARG CODEX_VERSION
ARG OPENCODE_VERSION
RUN mkdir -p /etc/claude-code /etc/profile.d /usr/local/lib/argus/bin /usr/local/lib/argus/git-hooks /usr/local/lib/argus/pycpu \
 && chmod 755 /etc/claude-code /etc/profile.d /usr/local/lib/argus /usr/local/lib/argus/bin /usr/local/lib/argus/git-hooks /usr/local/lib/argus/pycpu
RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      git openssh-client rsync python3 python3-venv make ca-certificates curl \
      ripgrep jq wget patch \
 && rm -rf /var/lib/apt/lists/* \
 && for b in ssh ssh-keygen ssh-keyscan rsync git python3 make rg jq wget patch; do command -v "$b" || exit 1; done
# kubectl, pinned and checksum verified.
COPY --chmod=0755 install-kubectl.sh /tmp/install-kubectl.sh
RUN sh /tmp/install-kubectl.sh && rm -f /tmp/install-kubectl.sh && command -v kubectl
# gitleaks, pinned and checksum verified (argus-task deliver runs gitleaks on every repo).
COPY --chmod=0755 install-gitleaks.sh /tmp/install-gitleaks.sh
RUN sh /tmp/install-gitleaks.sh && rm -f /tmp/install-gitleaks.sh && test "$(gitleaks version)" = "8.30.1"
# uv as a standalone binary, pinned and checksum verified.
COPY --chmod=0755 install-uv.sh /tmp/install-uv.sh
RUN sh /tmp/install-uv.sh && rm -f /tmp/install-uv.sh && command -v uv
# Coding CLIs. claude, codex and opencode are pinned npm packages (versions from
# deploy/worker-agent/engines/engine-pins.sh, passed by build.sh); the rest are checksummed
# downloads. No Copilot CLI (deferred, spec 3.4). dsh only with --build-arg ARGUS_DSH_ENABLED=true.
RUN test -n "$CLAUDE_CODE_VERSION" && test -n "$CODEX_VERSION" && test -n "$OPENCODE_VERSION" \
 && npm install -g --no-audit --no-fund \
      "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" "@openai/codex@${CODEX_VERSION}" "opencode-ai@${OPENCODE_VERSION}"
COPY install-cursor-agent.sh install-agy.sh install-muse.sh install-dsh.sh /tmp/argus-engines/
RUN sh /tmp/argus-engines/install-cursor-agent.sh \
 && sh /tmp/argus-engines/install-agy.sh \
 && sh /tmp/argus-engines/install-muse.sh \
 && if [ "$ARGUS_DSH_ENABLED" = true ]; then \
      apt-get update \
   && apt-get install -y --no-install-recommends xz-utils openssl \
   && rm -rf /var/lib/apt/lists/* \
   && sh /tmp/argus-engines/install-dsh.sh; \
    fi \
 && rm -rf /tmp/argus-engines \
 && claude --version && codex --version && opencode --version && agent --version && agy --version && muse --version \
 && if [ "$ARGUS_DSH_ENABLED" = true ]; then command -v dsh; fi
# gitea-api.mjs imports undici from here (same pin as the NanoClaw image).
RUN npm install --prefix /usr/local/lib/argus-gitea --omit=dev --no-audit --no-fund undici@8.12.2
# Argus-owned tools (packages/worker-tools/), at the paths the NanoClaw tools layer uses.
COPY --chmod=0644 anthropic-redirect.mjs /usr/local/bin/anthropic-redirect.mjs
COPY --chmod=0755 argus-delegate.mjs /usr/local/bin/argus-delegate
COPY --chmod=0644 opencode-gateway.mjs account-settings.mjs model-policy.mjs model-policy.defaults.json milestones.mjs livelog.mjs changes.mjs review-target.mjs usage.mjs gitea-api.mjs github-api.mjs /usr/local/bin/
COPY --chmod=0755 gitea-api.mjs /usr/local/bin/argus-gitea-api
COPY --chmod=0755 github-api.mjs /usr/local/bin/argus-github-api
COPY --chmod=0755 argus-task.mjs /usr/local/bin/argus-task
COPY --chmod=0644 command_guard.py commit_attribution.py repeat_guard.py /usr/local/lib/argus/
COPY --chmod=0644 claude-managed-settings.json /etc/claude-code/managed-settings.json
COPY --chmod=0755 probe-managed-settings.sh /usr/local/lib/argus/probe-managed-settings.sh
ENV ARGUS_CLAUDE_MANAGED_SETTINGS=/etc/claude-code/managed-settings.json
COPY --chmod=0755 argus-git /usr/local/lib/argus/bin/git
COPY --chmod=0644 argus-worker-login-path.sh /etc/profile.d/argus-worker-path.sh
COPY --chmod=0755 git-hooks/commit-msg /usr/local/lib/argus/git-hooks/commit-msg
# Codex sandbox profile (spec 3.4), beside the other Argus assets.
COPY --chmod=0644 argus-codex-worker.apparmor argus-codex-worker.seccomp.json /usr/local/lib/argus/
# Resource hygiene (docs/specs/agent-resource-hygiene.spec.md).
COPY --chmod=0644 argus-oom-priority.sh argus-cpu-count.sh argus-cpu-count.cjs /usr/local/lib/argus/
COPY --chmod=0644 argus-cpu-count-sitecustomize.py /usr/local/lib/argus/pycpu/sitecustomize.py
# Build-time checks: any failure fails the build.
RUN echo '{"tool_name":"Bash","tool_input":{"command":"rm -rf /"}}' \
      | python3 /usr/local/lib/argus/command_guard.py | grep -q '"deny"' \
 && python3 /usr/local/lib/argus/commit_attribution.py validate-msg /etc/claude-code/managed-settings.json \
 && test -r /etc/claude-code/managed-settings.json \
 && test "$ARGUS_CLAUDE_MANAGED_SETTINGS" = /etc/claude-code/managed-settings.json \
 && /usr/local/lib/argus/probe-managed-settings.sh "$ARGUS_CLAUDE_MANAGED_SETTINGS" \
 && test -x /usr/local/lib/argus/bin/git \
 && test -x /usr/local/lib/argus/git-hooks/commit-msg \
 && for b in ssh rsync git python3 uv make rg jq wget patch kubectl gitleaks claude codex opencode agent agy muse argus-task argus-delegate argus-gitea-api argus-github-api; do command -v "$b" >/dev/null || { echo "missing $b"; exit 1; }; done \
 && test "$(gitleaks version)" = "8.30.1"
RUN id node | grep -q 'uid=1000'
USER node
LABEL dev.argus.worker-agent="openssh-client rsync python3 uv make ripgrep jq wget patch kubectl gitleaks claude codex opencode agent agy muse argus-delegate command-guard argus-task"
