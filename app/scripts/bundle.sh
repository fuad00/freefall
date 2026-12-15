#!/bin/sh
# Build Freefall.app and FixtureApp.app into app/build/.
#
#   scripts/bundle.sh                  release build, ad-hoc signature
#   FREEFALL_CONFIG=debug scripts/bundle.sh debug build (faster, smaller disk use)
#   FREEFALL_SIGN_ID="Developer ID Application: Name (TEAMID)" scripts/bundle.sh
#                                      Developer ID signature with hardened runtime
#                                      and a secure timestamp (ready to notarize)
#   FREEFALL_LOCAL_SIGN=1 scripts/bundle.sh
#                                      stable self-signed identity from
#                                      local-identity.sh, so macOS keeps the app's
#                                      privacy permissions across rebuilds (this Mac only)
#
# Notarization is a separate, manual step (xcrun notarytool); this script never
# uploads anything.
set -eu
cd "$(dirname "$0")/.."

CONFIG="${FREEFALL_CONFIG:-release}"
SIGN_ID="${FREEFALL_SIGN_ID:-}"
# An opt-in local Apple Development certificate takes precedence over the
# self-signed fallback. Never silently switch identity if the pinned one expires.
DEV_ID=""
if [ -z "$SIGN_ID" ]; then
  DEV_ID="$(git config --local --get freefall.developmentIdentity 2>/dev/null || true)"
  if [ -n "$DEV_ID" ]; then
    if ! printf '%s\n' "$DEV_ID" | grep -Eq '^[0-9A-Fa-f]{40}$' ||
       ! security find-identity -v -p codesigning | awk -v id="$DEV_ID" '
         toupper($2) == toupper(id) && /"Apple Development:/ && !/CSSMERR/ {found=1}
         END {exit !found}'; then
      echo "Pinned Apple Development identity unavailable. Check freefall.developmentIdentity in local git config." >&2
      exit 1
    fi
  fi
fi
OUT="build"
# A secure timestamp needs a certificate Apple's timestamp server accepts; a local one has none.
TIMESTAMP="--timestamp"
SIGN_KC=""
if [ -z "$SIGN_ID" ] && [ -z "$DEV_ID" ] && [ "${FREEFALL_LOCAL_SIGN:-0}" = 1 ]; then
  SIGN_ID="$(scripts/local-identity.sh)"
  TIMESTAMP="--timestamp=none"
  SIGN_KC="$HOME/Library/Keychains/freefall-signing.keychain-db"
  # codesign only finds identities on the user's keychain search list, so add
  # the signing keychain while this script runs and put the list back after.
  OLD_KCS="$(security list-keychains -d user)"
  trap 'eval "security list-keychains -d user -s $OLD_KCS"' EXIT
  eval "security list-keychains -d user -s $OLD_KCS \"\$SIGN_KC\""
fi

sign() {
  if [ -n "$SIGN_KC" ]; then codesign --keychain "$SIGN_KC" "$@"; else codesign "$@"; fi
}

echo "==> swift build -c $CONFIG (FreefallApp, FixtureApp, freefall-client)"
swift build -c "$CONFIG" --product FreefallApp
swift build -c "$CONFIG" --product FixtureApp
swift build -c "$CONFIG" --product freefall-client
BIN="$(swift build -c "$CONFIG" --show-bin-path)"

make_app() {
  name="$1"; exe="$2"; plist="$3"; ents="$4"; icon="${5:-}"
  app="$OUT/$name.app"
  rm -rf "$app"
  mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
  cp "$BIN/$exe" "$app/Contents/MacOS/$name"
  cp "$plist" "$app/Contents/Info.plist"
  # Opt-in local builds only. Keep the shared brain.json untouched.
  if [ "$name" = Freefall ] && [ "${FREEFALL_WORKTREE_BRAIN:-0}" = 1 ]; then
    root="$(cd .. && pwd -P)"
    test -x "$root/.venv/bin/python" || { echo "Install the worktree venv first" >&2; exit 1; }
    plutil -insert FreefallWorktreeRoot -string "$root" "$app/Contents/Info.plist"
  fi
  if [ -n "$icon" ]; then
    cp "$icon" "$app/Contents/Resources/$(basename "$icon")"
  fi
  printf 'APPL????' > "$app/Contents/PkgInfo"
  if [ "$name" = Freefall ] && [ -n "$DEV_ID" ]; then
    codesign --force --options runtime --timestamp=none --entitlements "$ents" --sign "$DEV_ID" "$app"
  elif [ -n "$SIGN_ID" ]; then
    sign --force --options runtime "$TIMESTAMP" --entitlements "$ents" --sign "$SIGN_ID" "$app"
  else
    codesign --force --options runtime --entitlements "$ents" --sign - "$app"
  fi
  codesign --verify --strict "$app"
  echo "    built $app ($(codesign -dv "$app" 2>&1 | grep -E '^(Identifier|Signature)' | tr '\n' ' '))"
}

mkdir -p "$OUT"
make_app "Freefall" FreefallApp Resources/Freefall-Info.plist Resources/Freefall.entitlements Resources/AppIcon.icns
make_app "FixtureApp" FixtureApp Resources/FixtureApp-Info.plist Resources/FixtureApp.entitlements
# Headless client next to the apps, same signature.
cp "$BIN/freefall-client" "$OUT/freefall-client"
if [ -n "$SIGN_ID" ]; then
  sign --force --options runtime "$TIMESTAMP" --sign "$SIGN_ID" "$OUT/freefall-client"
else
  codesign --force --options runtime --sign - "$OUT/freefall-client"
fi

plutil -lint "$OUT/Freefall.app/Contents/Info.plist" "$OUT/FixtureApp.app/Contents/Info.plist" >/dev/null
echo "==> done: $OUT/Freefall.app $OUT/FixtureApp.app $OUT/freefall-client"
if [ -z "$SIGN_ID" ] && [ -z "$DEV_ID" ]; then
  echo "    ad-hoc signed; set FREEFALL_SIGN_ID to sign with a Developer ID (then notarize with xcrun notarytool)"
  echo "    rebuilding drops macOS permissions; FREEFALL_LOCAL_SIGN=1 (make app-stable) keeps them"
fi
