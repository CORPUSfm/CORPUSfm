#!/bin/bash
# The desktop handoff from the staging .pkg to the interactive installer (packet 1469).
# Installer.app only STAGES the package; this window starts the existing `sudo bash install.sh` in the
# staged folder, after saying what it is and what will happen. It changes nothing by itself.
DIR="$(cd "$(dirname "$0")" && pwd -P)" || exit 1
VER="$(/usr/bin/sed -nE 's/^[[:space:]]*"installer_version": "([^"]*)",?$/\1/p' "$DIR/installer-manifest.json" 2>/dev/null)"

printf '\033]0;CORPUSfm Setup\007'
cat <<TXT

  CORPUSfm ${VER:-} setup
  ─────────────────────────────────────────────────────────────────────────
  The macOS package copied the installer files to:
      $DIR

  CORPUSfm is NOT installed yet. This window runs its installer:
      sudo bash install.sh

  What happens next:
    1. macOS asks for YOUR Mac password (sudo), because the installer runs
       as root. Nothing is shown while you type it.
    2. The installer checks this Mac and FileMaker Server, then asks you to
       confirm the installation locations, your FileMaker Server admin
       account, and a name and password for the first CORPUSfm administrator.
    3. It shows its plan and asks "Proceed?" before it changes anything.
       Applying the web proxy briefly restarts the FileMaker Server web
       server (WebDirect, OData and the Admin Console).

  Press Return to continue, or close this window to stop without changes.
TXT
read -r _ || exit 0
cd "$DIR" || exit 1
if [[ $EUID -eq 0 ]]; then exec /bin/bash install.sh; fi
exec /usr/bin/sudo -p "  Mac password for %u (sudo): " /bin/bash install.sh
