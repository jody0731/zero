#!/bin/sh
# Install the self-contained command for this user.
# Usage: install.sh [--bin DIR] [--dir DIR] [--version VERSION]
# Use the signed candidate's installer, which embeds the publisher key.
# ZERO_RELEASES_URL sets the release mirror. It cannot set the key.
# Installation leaves ZERO_HOME untouched.
set -eu

SOURCE=${ZERO_RELEASES_URL:-https://github.com/jody0731/zero}
SOURCE=${SOURCE%/}
BIN=""
DIR=""
VERSION=""
while [ $# -gt 0 ]; do
    case "$1" in
        --bin | --dir | --version)
            if [ $# -lt 2 ]; then
                echo "install.sh: $1 needs a value" >&2
                exit 2
            fi
            case "$1" in
                --bin) BIN=$2 ;;
                --dir) DIR=$2 ;;
                --version) VERSION=$2 ;;
            esac
            shift 2
            ;;
        -h | --help)
            sed -n '2,6p' "$0" | sed 's/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "install.sh: unknown option $1 (see --help)" >&2
            exit 2
            ;;
    esac
done

case "$(uname -s):$(uname -m)" in
    Linux:x86_64) MACHINE=x86_64-linux ;;
    Darwin:arm64) MACHINE=aarch64-macos ;;
    *)
        echo "ZERO needs x86_64 Linux or Apple Silicon macOS. Found $(uname -s) $(uname -m)." >&2
        exit 1
        ;;
esac

# What the installer and ZERO need, all of it said at once; the package names
# are Debian's and Ubuntu's
missing=""
if command -v curl >/dev/null 2>&1; then
    FETCH=curl
elif command -v wget >/dev/null 2>&1; then
    FETCH=wget
else
    missing="$missing curl"
fi
command -v tar >/dev/null 2>&1 || missing="$missing tar"
command -v gzip >/dev/null 2>&1 || missing="$missing gzip"
if command -v sha256sum >/dev/null 2>&1; then
    SUM="sha256sum"
elif command -v shasum >/dev/null 2>&1; then
    SUM="shasum -a 256"
else
    missing="$missing coreutils"
fi
command -v openssl >/dev/null 2>&1 || missing="$missing openssl"
if [ "$MACHINE" = x86_64-linux ]; then
    command -v bwrap >/dev/null 2>&1 || missing="$missing bubblewrap"
fi
if [ -n "$missing" ]; then
    echo "ZERO needs:$missing" >&2
    echo "On Debian or Ubuntu: sudo apt install$missing" >&2
    exit 1
fi

# A file to a path
fetch() {
    if [ "$FETCH" = curl ]; then
        curl -fsSL --retry 2 -o "$2" "$1"
    else
        wget -q -O "$2" "$1"
    fi
}

# Where a URL leads, its redirects followed
lands() {
    if [ "$FETCH" = curl ]; then
        curl -fsSL -o /dev/null -w '%{url_effective}' "$1"
    else
        wget -q -O /dev/null --server-response "$1" 2>&1 |
            sed -n 's/^ *[Ll]ocation: *//p' | tail -n 1 | tr -d '\r'
    fi
}

# The newest release: where releases/latest leads, a tag page
if [ -z "$VERSION" ]; then
    if ! page=$(lands "$SOURCE/releases/latest"); then
        echo "ZERO's installer couldn't reach $SOURCE." >&2
        exit 1
    fi
    VERSION=${page##*/tag/v}
fi
if ! printf '%s\n' "$VERSION" | grep -Eq '^(0|[1-9][0-9]{0,8})(\.(0|[1-9][0-9]{0,8})){2,3}$' ||
    [ "$VERSION" != "$(printf '%s' "$VERSION" | tr -cd '0-9.')" ]; then
    echo "ZERO's installer found no release at $SOURCE." >&2
    exit 1
fi

NAME="zero-$VERSION-$MACHINE.tar.gz"
URL="$SOURCE/releases/download/v$VERSION/$NAME"
SCRATCH=$(mktemp -d)
trap 'rm -rf "$SCRATCH"' EXIT
trap 'exit 1' INT TERM
cat > "$SCRATCH/publisher.pem" <<'PEM'
@ZERO_PUBLISHER_PEM@
PEM
if ! grep -q '^-----BEGIN PUBLIC KEY-----$' "$SCRATCH/publisher.pem"; then
    echo "Use install.sh from the ZERO release assets. This source template has no publisher key." >&2
    exit 1
fi
echo "Fetching $NAME from $SOURCE."
MANIFEST="$SOURCE/releases/download/v$VERSION/zero-$VERSION-$MACHINE.manifest"
fetch "$MANIFEST" "$SCRATCH/manifest"
fetch "$MANIFEST.sig" "$SCRATCH/signature"
openssl dgst -sha256 -verify "$SCRATCH/publisher.pem" -signature "$SCRATCH/signature" "$SCRATCH/manifest"
if [ "$(head -n 1 "$SCRATCH/manifest")" != "ZERO $VERSION $MACHINE" ]; then
    echo "The release signature names another version or machine." >&2
    exit 1
fi
fetch "$URL.sha256" "$SCRATCH/$NAME.sha256"
fetch "$URL" "$SCRATCH/$NAME"
actual=$(cd "$SCRATCH" && $SUM "$NAME" | cut -d ' ' -f 1)
printf '%s  %s\n' "$actual" "$NAME" > "$SCRATCH/actual"
if ! cmp -s "$SCRATCH/actual" "$SCRATCH/$NAME.sha256" ||
   ! grep -Fqx "$actual  $NAME" "$SCRATCH/manifest"; then
    echo "$NAME's sha256 isn't the one its release states. Nothing was installed." >&2
    exit 1
fi
mkdir "$SCRATCH/unpacked"
tar -xzf "$SCRATCH/$NAME" -C "$SCRATCH/unpacked"
RELEASE="$SCRATCH/unpacked/zero-$VERSION"
if [ ! -x "$RELEASE/bin/zero" ]; then
    echo "$NAME isn't a release archive of ZERO; nothing was installed." >&2
    exit 1
fi

# The release publishes its engine and command together.
set -- install
if [ -n "$BIN" ]; then
    set -- "$@" --bin "$BIN"
fi
if [ -n "$DIR" ]; then
    set -- "$@" --dir "$DIR"
fi
"$RELEASE/bin/zero" "$@"
