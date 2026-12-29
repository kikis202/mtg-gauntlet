#!/usr/bin/env bash
# Download the pinned Forge release into ./forge and a private Java 17 into ./java,
# then build the decision recorder into ./build.
# Java 17 on purpose: Forge stops a stuck AI with Thread.stop(), which newer Java
# versions no longer support, so stuck AI threads would keep eating CPU.
set -euo pipefail
cd "$(dirname "$0")"
[ "$(uname -sm)" = "Linux x86_64" ] || { echo "This script only supports Linux x86_64" >&2; exit 1; }
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/mtg-gauntlet-dl"
mkdir -p "$CACHE"

# install DIR PROOF_FILE SHA256 URL [TAR_OPTION...]
install() {
  local dir=$1 proof=$2 sha=$3 url=$4 file="$CACHE/${4##*/}"
  shift 4
  if [ -f "$dir/$proof" ]; then echo "./$dir is already set up"; return; fi
  [ ! -e "$dir" ] || { echo "./$dir holds something else; move it away first" >&2; exit 1; }
  echo "$sha  $file" | sha256sum -c --status 2>/dev/null || curl -fL --progress-bar -o "$file" "$url"
  echo "$sha  $file" | sha256sum -c --quiet
  rm -rf "$dir.tmp" && mkdir "$dir.tmp"
  tar xf "$file" -C "$dir.tmp" "$@"
  mv "$dir.tmp" "$dir"
  echo "./$dir ready"
}

install forge forge-gui-desktop-2.0.16-jar-with-dependencies.jar \
  feb1338c2f4a8c62e9289b6270caa7fcc38f2441d5ec4d7cff237c2c1a3b15d0 \
  https://github.com/Card-Forge/forge/releases/download/forge-2.0.16/forge-installer-2.0.16.tar.bz2
install java bin/javac \
  0b0ac5eab6db6abaec68c9913bcddb31321e5da411c45073d520d9c125e6f7b4 \
  https://github.com/adoptium/temurin17-binaries/releases/download/jdk-17.0.21.1%2B2/OpenJDK17U-jdk_x64_linux_hotspot_17.0.21.1_2.tar.gz \
  --strip-components=1

rm -rf build && mkdir -p build/recorder
java/bin/javac -nowarn -d build/recorder -cp forge/forge-gui-desktop-2.0.16-jar-with-dependencies.jar recorder/forge/ai/*.java
echo "./build/recorder ready"
