# Run fastfetch on interactive login shells (skipping non-TTYs and serial consoles).
case $- in
    *i*) ;;
    *) return 0 ;;
esac

[ -t 1 ] || return 0

case "$(tty 2>/dev/null || true)" in
    /dev/ttyS*|/dev/ttyAMA*|/dev/hvc*) return 0 ;;
esac

if command -v fastfetch >/dev/null 2>&1; then
    fastfetch || true
fi
