# fetch URL FILE SHA256: download into $CACHE once, and refuse it unless its
# SHA-256 matches.  Sourced by build_app.sh and lock_requirements.sh.

CACHE="${CACHE:-$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/.cache}"
mkdir -p "$CACHE"

fetch() {
    local url="$1" file="$2" want="$3" path="$CACHE/$2"
    if [[ ! -f "$path" ]]; then
        echo "  downloading $file"
        curl -sSfL --retry 3 -o "$path.part" "$url"
        mv "$path.part" "$path"
    fi
    local got
    got="$(shasum -a 256 "$path" | cut -d' ' -f1)"
    if [[ "$got" != "$want" ]]; then
        echo "error: $file has SHA-256 $got, expected $want" >&2
        rm -f "$path"
        exit 1
    fi
}
