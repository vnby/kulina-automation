#!/bin/zsh
set -euo pipefail

readonly PROJECT_DIR="${0:A:h:h}"
readonly LABEL="com.alvin.kulina-automation"
readonly TARGET="$HOME/Library/LaunchAgents/$LABEL.plist"
readonly TEMPLATE="$PROJECT_DIR/support/$LABEL.plist.template"
readonly LOG_DIR="$HOME/Library/Logs/kulina-automation"
readonly PYTHON="/opt/homebrew/bin/python3"
readonly CODEX_BIN="$(command -v codex)"
readonly CODEX_DIR="${CODEX_BIN:h}"

mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR"
/usr/bin/sed \
  -e "s#__PROJECT_DIR__#$PROJECT_DIR#g" \
  -e "s#__PYTHON__#$PYTHON#g" \
  -e "s#__CODEX_DIR__#$CODEX_DIR#g" \
  -e "s#__LOG_DIR__#$LOG_DIR#g" \
  "$TEMPLATE" > "$TARGET"
/usr/bin/plutil -lint "$TARGET"
/bin/launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
/bin/launchctl bootstrap "gui/$(id -u)" "$TARGET"
/bin/launchctl enable "gui/$(id -u)/$LABEL"
/bin/launchctl kickstart -k "gui/$(id -u)/$LABEL"
print "Installed persistent $LABEL daemon with live ordering controlled by config.toml."
