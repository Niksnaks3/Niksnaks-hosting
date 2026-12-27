#!/usr/bin/env bash
# Build the app into the local repo and update the installed copy in place.
#
# For use during development. build.sh makes a bundle for other people. This script skips
# the bundle and lets ostree copy only the files that changed.
set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$PROJECT_ROOT"

APP_ID="io.github.niksnaks3.Niksnaks-hosting"
MANIFEST="packaging/flatpak/$APP_ID.yml"
REPO="$PROJECT_ROOT/build/flatpak-repo"
REMOTE="niksnaks-local"
OLD_APP_ID="com.niksnakshosting.NiksnaksHosting"

command -v flatpak >/dev/null || { echo "flatpak is not installed."; exit 1; }
command -v flatpak-builder >/dev/null || { echo "flatpak-builder is not installed."; exit 1; }

# Flatpak only moves the old data when the new ID has none yet, so a first run of a separate
# install would leave the servers behind.
if [ -d "$HOME/.var/app/$OLD_APP_ID" ] && [ ! -L "$HOME/.var/app/$OLD_APP_ID" ] \
  && [ ! -e "$HOME/.var/app/$APP_ID" ]; then
  echo "Your servers are still in the data folder of the old app ID, $OLD_APP_ID."
  echo "Move them first. The README explains how, under 'Moving from the old app ID'."
  exit 1
fi

echo "==> Ensuring Flathub remote and GNOME runtime"
flatpak remote-add --if-not-exists --user flathub https://dl.flathub.org/repo/flathub.flatpakrepo

echo "==> Building into $REPO"
flatpak-builder \
  --user \
  --force-clean \
  --install-deps-from=flathub \
  --repo="$REPO" \
  build/flatpak-build \
  "$MANIFEST"

# This repo is local and unsigned, so skip the GPG check and hide it from app listings.
flatpak remote-add --user --if-not-exists --no-gpg-verify --no-enumerate "$REMOTE" "$REPO"
flatpak remote-modify --user --no-gpg-verify --url="file://$REPO" "$REMOTE"

if flatpak info --user "$APP_ID" >/dev/null 2>&1; then
  origin="$(flatpak info --user --show-origin "$APP_ID")"
  if [ "$origin" != "$REMOTE" ]; then
    # Installed from a bundle. Its origin has no URL and cannot update, so point it at the
    # repo that was just built.
    echo "==> Repointing origin '$origin' at the local repo"
    flatpak remote-modify --user --no-gpg-verify --url="file://$REPO" "$origin"
  fi
  echo "==> Updating the installed app"
  flatpak update --user -y "$APP_ID"
else
  echo "==> Not installed yet, installing"
  flatpak install --user -y "$REMOTE" "$APP_ID"
fi

echo
echo "Done. Run it with: flatpak run $APP_ID"
