# Pinned versions of the npm-installed coding CLIs. Sourced by install-engines.sh (the NanoClaw
# overlay writes them into its cli-tools.json) and by deploy/worker-agent/build.sh (the standalone
# worker image). The one place these pins live; bump here only.
CODEX_VERSION="0.162.1"
OPENCODE_VERSION="1.18.27"
# Claude Code in both agent images (the overlay replaces the pin of NanoClaw's checkout). Not below
# 2.1.341 without re-running packages/worker-tools/security/claude_project_settings.py: with 2.1.296 a
# repository's settings `env` could switch the command guard off (native worker spec 3.1).
# The API's login client has its own pin (argus_api/accounts/clients.py, login clients spec).
CLAUDE_CODE_VERSION="2.1.341"
