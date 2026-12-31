#!/bin/bash
# Developer-only offline build. Populate the cache with dart pub get --enforce-lockfile first.
set -euo pipefail
cd "$(dirname "$0")"
"${DART_BIN:-dart}" pub get --offline --enforce-lockfile
mkdir -p build
bwrap --unshare-net --die-with-parent --ro-bind / / --tmpfs /tmp --dev /dev --proc /proc \
  --ro-bind "$PWD" /tmp/src --bind "$PWD/build" /tmp/out --chdir /tmp/src \
  --setenv HOME /tmp --setenv DART_SUPPRESS_ANALYTICS true \
  "${DART_BIN:-dart}" compile exe -S /tmp/out/debug -o /tmp/out/maprisma-core bin/checks.dart
sha256sum build/maprisma-core
