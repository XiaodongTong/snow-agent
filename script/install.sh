#!/bin/sh
set -eu

add_profile_line() {
    if ! grep -Fqx -- "$2" "$1" 2>/dev/null; then
        printf '\n%s\n' "$2" >> "$1"
    fi
}

add_to_path() {
    case ":$PATH:" in
        *":$bin:"*) return ;;
    esac

    login_shell=${SHELL:-sh}
    quoted_bin=$(printf '%s' "$bin" | sed "s/'/'\\\\''/g")
    line="export PATH='$quoted_bin':\$PATH"
    case "${login_shell##*/}" in
        zsh) profile="${ZDOTDIR:-$HOME}/.zshrc" ;;
        bash)
            login_profile="$HOME/.profile"
            for file in "$HOME/.bash_profile" "$HOME/.bash_login"; do
                if [ -f "$file" ]; then
                    login_profile=$file
                    break
                fi
            done
            add_profile_line "$login_profile" "$line"
            profile="$HOME/.bashrc"
            ;;
        fish)
            profile="${XDG_CONFIG_HOME:-$HOME/.config}/fish/conf.d/snow-agent.fish"
            mkdir -p "$(dirname "$profile")"
            fish_bin=$(printf '%s' "$bin" | sed "s/[\\\\']/\\\\&/g")
            line="fish_add_path -- '$fish_bin'"
            ;;
        *) profile="$HOME/.profile" ;;
    esac
    add_profile_line "$profile" "$line"
    printf 'Open a new terminal to use snow on PATH. In this terminal, run "%s/snow".\n' "$bin"
}

main() {
    tag=${1:-@SNOW_RELEASE_TAG@}
    if [ "$#" -gt 1 ] || ! printf '%s\n' "$tag" | grep -Eq '^v[0-9]+\.[0-9]+\.[0-9]+$'; then
        printf 'Usage: install.sh [vX.Y.Z]\n' >&2
        exit 1
    fi

    system=$(uname -s)
    machine=$(uname -m)
    target=
    case "$system" in
        Darwin)
            if [ "$(sysctl -n hw.optional.arm64 2>/dev/null || true)" = 1 ]; then
                target=macos-arm64
                hash_command=shasum
            fi
            ;;
        Linux)
            if [ "$machine" = x86_64 ] && getconf GNU_LIBC_VERSION >/dev/null 2>&1; then
                target=linux-x86_64
                hash_command=sha256sum
            fi
            ;;
    esac
    if [ -z "$target" ]; then
        printf 'Snow has no standalone bundle for %s/%s. Linux requires x86_64 with glibc.\n' \
            "$system" "$machine" >&2
        exit 1
    fi

    prefix=${SNOW_INSTALL_DIR:-$HOME/.local/share/snow-agent}
    case "$prefix" in
        /*) ;;
        *) printf 'SNOW_INSTALL_DIR must be an absolute path.\n' >&2; exit 1 ;;
    esac
    umask 077
    bin="$prefix/bin"
    mkdir -p "$prefix/versions" "$bin"
    stage=$(mktemp -d "$prefix/.install-XXXXXXXX")
    trap 'rm -rf "$stage"' 0
    trap 'exit 1' HUP INT TERM

    stem="snow-agent-$tag-$target"
    archive="$stem.tar.gz"
    url="https://github.com/snow-ai-labs/snow-agent/releases/download/$tag"
    curl -fsSL --retry 2 --proto-redir '=https' --output "$stage/SHA256SUMS.txt" "$url/SHA256SUMS.txt"
    curl -fsSL --retry 2 --proto-redir '=https' --output "$stage/$archive" "$url/$archive"
    expected=$(awk -v file="$archive" '$2 == file { print $1 }' "$stage/SHA256SUMS.txt")
    if [ "$hash_command" = shasum ]; then
        actual=$(shasum -a 256 "$stage/$archive")
    else
        actual=$(sha256sum "$stage/$archive")
    fi
    actual=${actual%% *}
    if [ "$actual" != "$expected" ]; then
        printf 'SHA-256 verification failed for %s.\n' "$archive" >&2
        exit 1
    fi

    tar -xf "$stage/$archive" -C "$stage"
    key="$tag-$(printf '%.20s' "$actual")"
    # Give mv a fixed parent directory so an existing version is never treated as a destination.
    mv "$stage/$stem" "$stage/$key"
    installed="$prefix/versions/$key"
    if [ ! -d "$installed" ]; then
        mv -n "$stage/$key" "$prefix/versions/" || [ -d "$installed" ]
    fi
    if [ ! -d "$installed/_internal" ] ||
        [ "$("$installed/snow" --version)" != "snow-agent ${tag#v}" ]; then
        printf 'The downloaded Snow installation could not be started.\n' >&2
        exit 1
    fi

    cat > "$stage/launcher" <<'LAUNCHER'
#!/bin/sh
set -eu
root=$(CDPATH='' cd -P "$(dirname "$0")/.." && pwd)
IFS= read -r bundle < "$root/current"
exec "$root/versions/$bundle/snow" "$@"
LAUNCHER
    chmod 755 "$stage/launcher"
    cp -p "$stage/launcher" "$stage/snow-agent"
    mv -f "$stage/launcher" "$bin/snow"
    mv -f "$stage/snow-agent" "$bin/snow-agent"
    add_to_path
    printf '%s\n' "$key" > "$stage/current"
    mv -f "$stage/current" "$prefix/current"
    printf 'Installed Snow %s in %s.\n' "$tag" "$bin"
}

main "$@"
