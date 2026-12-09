# Pinned versions of the npm-installed coding CLIs. Sourced by install-engines.sh (the NanoClaw
# overlay writes them into its cli-tools.json) and by deploy/worker-agent/build.sh (the standalone
# worker image). The one place these pins live; bump here only.
CODEX_VERSION="0.162.1"
OPENCODE_VERSION="1.18.27"
# Claude Code: NanoClaw's checkout pins its own copy in container/cli-tools.json; the standalone image
# has no checkout, so this is the version that image installs (the version the fleet runs today).
CLAUDE_CODE_VERSION="2.1.296"
