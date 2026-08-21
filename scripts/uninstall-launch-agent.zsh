#!/bin/zsh
set -euo pipefail

readonly LABEL="com.alvin.kulina-automation"
readonly TARGET="$HOME/Library/LaunchAgents/$LABEL.plist"

/bin/launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
if [[ -f "$TARGET" ]]; then
  /bin/mv "$TARGET" "$HOME/.Trash/$LABEL.$EPOCHSECONDS.plist"
fi
print "Uninstalled $LABEL. Runtime state and logs were preserved."

