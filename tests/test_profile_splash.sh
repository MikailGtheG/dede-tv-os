#!/bin/sh
# Kodi's start screen shows the Dede TV (black) splash, not the Kodi logo.
set -eu
root="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"
init="$root/build/config/includes.chroot/usr/local/libexec/dede-kodi-profile-init"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT HUP INT TERM
export HOME="$tmp/home" DEDE_SKIN_ADDON="$tmp/skin/addon.xml"
export DEDE_SPLASH="$root/build/config/includes.chroot/usr/share/dede-tv/splash.png"
mkdir -p "$HOME" "$tmp/skin"
printf '%s\n' '<addon id="skin.dede-tv"/>' > "$DEDE_SKIN_ADDON"
chmod 755 "$HOME"
sh "$init" >/dev/null 2>&1 || true
cmp "$DEDE_SPLASH" "$HOME/.kodi/media/splash.png"
# A splash replaced by a link is put back as a plain file, the target untouched.
printf 'other\n' > "$tmp/target"
rm "$HOME/.kodi/media/splash.png"
ln -s "$tmp/target" "$HOME/.kodi/media/splash.png"
sh "$init" >/dev/null 2>&1 || true
test ! -L "$HOME/.kodi/media/splash.png"
cmp "$DEDE_SPLASH" "$HOME/.kodi/media/splash.png"
grep -qx other "$tmp/target"
echo "PASS: Dede TV splash"
