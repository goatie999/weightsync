#!/bin/sh
# Run from the root of your clone of goatie999/weightsync, after unzipping the bundle over it.
set -e
# Remove the old package directory (git forgets it; the new weightsync/ replaces it).
git rm -r -q --cached scale2zwift 2>/dev/null || true
rm -rf scale2zwift
git checkout -B rename-weightsync
git add -A
git status --short
git commit -m "Rename scale2zwift to weightsync; add Dreeve destination

Renames the package, image, container, volume and UI to weightsync so the fork
does not conflict with the original project. Adds a Dreeve client and UI card,
per-destination sync tracking, and points docker-compose and the README at
ghcr.io/goatie999/weightsync."
echo "Now run: python -m pytest && git push -u origin rename-weightsync"
