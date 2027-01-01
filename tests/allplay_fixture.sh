# Minimal offline package double. All paths are relative to an isolated test root.
set -eu
PACKAGE_ROOT=$PWD
cd "${TEST_ROOT:?}"
live=$PWD/home/live
src=$live
layout=none
if [ -d "$live" ]; then layout=live
elif [ -d tmp/allplay-tesla ]; then layout=tmp; src=$PWD/tmp/allplay-tesla
fi
fail() { echo "ERROR=$1" >&2; exit 1; }
version=none
build=0
identity=no
if [ "$layout" != none ]; then
    [ -f "$src/restart_media.sh" ] || fail '布局不受支持'
    version=unknown
    if [ -f "$src/VERSION" ]; then version=$(cat "$src/VERSION"); fi
    if [ -f "$src/BUILD" ]; then build=$(cat "$src/BUILD"); fi
    if [ -s "$src/identity/identity.pk8" ] && [ -s "$src/identity/certificate.p7b" ]; then identity=yes; fi
fi
generation=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
if [ -f generation ]; then generation=$(cat generation); fi
chain=no
state=none
running=no
if [ "$layout" != none ]; then
    state=legacy
    if [ -f "$src/install.sh" ]; then
        state=degraded
        if [ -f home/autostart.sh ] && cmp -s "$src/install.sh" home/.bootstrap/install.sh; then
            chain=yes
            state=ready
            running=yes
        fi
    fi
fi
case $1 in
status)
    printf 'DEST=/home/allplay-tesla/live\nVERSION=%s\nIDENTITY=%s\nLAYOUT=%s\nBUILD=%s\n' "$version" "$identity" "$layout" "$build"
    printf 'GENERATION=%s\n' "$generation"
    if [ -f protocol ]; then cat protocol; else
        printf 'PROTOCOL=2\nCHAIN=%s\nMOTION=fresh\nIDLE=yes\n' "$chain"
    fi
    if [ -f invalid-mode ]; then
        echo CONFIG=invalid
        echo MODE=unknown
        state=degraded
    else
        echo CONFIG=ok
        echo MODE=0
    fi
    if [ -f observer ]; then
        cat observer
    elif [ -f flags ] && grep -Fxq STATE=pending flags; then
        echo RECOVERY_IDLE=yes
    else
        echo RECOVERY_IDLE=no
    fi
    if [ -f fail-once ] && [ "$version" != none ]; then
        rm fail-once
        printf 'STATE=failed\nRUNNING=yes\nUPDATER=yes\nBUSY=no\nPARKED=yes\n'
    elif [ -f flags ]; then cat flags; else
        printf 'STATE=%s\nRUNNING=%s\nUPDATER=%s\nBUSY=no\nPARKED=yes\n' "$state" "$running" "$running"
    fi
    exit 0 ;;
recover)
    [ "$#" = 3 ] && [ "$2" = --expected-generation ] && [ "$3" = "$generation" ] || exit 1
    rm flags
    echo RECOVERED=yes
    if [ -f invalid-mode ]; then state=degraded; echo BACKUP=/home/allplay-tesla/previous; fi
    if [ -f restored-health ]; then state=$(cat restored-health); fi
    echo "RESTORED_HEALTH=$state"
    exit 0 ;;
apply)
    [ "$2" = --expected-version ] && [ "$3" = "$version" ] || fail '版本已变化'
    [ "$4" = --expected-generation ] && [ "$5" = "$generation" ] || fail '代次已变化'
    shift 5
    if [ -f invalid-mode ]; then
        [ "$1" = --repair ] && [ "$2" = --reset-mode ] || exit 1
        shift 2
        rm invalid-mode
        if [ ! -f missing-receipt ]; then echo CONFIG_BACKUP=/home/allplay-tesla/previous/config; fi
    elif [ "$layout" != none ] && { [ "$chain" = no ] || [ "$version" = "$(cat "$PACKAGE_ROOT/VERSION")" ]; }; then
        [ "$1" = --repair ] || exit 1
        shift
    fi ;;
*) exit 1 ;;
esac
if [ -f error ]; then fail "$(cat error)"; fi
mkdir -p home
cp -R "$PACKAGE_ROOT" home/new
if [ "$layout" != none ]; then
    for item in identity phone-state wired-pair; do
        if [ -d "$src/$item" ]; then cp -Rp "$src/$item" home/new/; fi
    done
    mv "$src" home/previous
    echo BACKUP=/home/allplay-tesla/previous
fi
if [ "$#" -gt 0 ]; then
    [ "$1" = --mfi-dir ] && [ "$#" = 2 ] || exit 1
    rm -rf home/new/identity
    cp -Rp "$2" home/new/identity
fi
mv home/new "$live"
mkdir -p home/.bootstrap
cp "$live/install.sh" home/.bootstrap/install.sh
echo fixture > home/autostart.sh
echo "INSTALLED=$(cat "$live/VERSION")"
if [ -f wrong ]; then echo 3 > "$live/BUILD"; fi
