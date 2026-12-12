# Run fastfetch on interactive login shells (skipping non-TTYs and serial consoles).
if status is-interactive; and status is-login; and isatty stdout
    set -l current_tty (tty 2>/dev/null)
    switch $current_tty
        case '/dev/ttyS*' '/dev/ttyAMA*' '/dev/hvc*'
            return
    end

    if command -q fastfetch
        fastfetch; or true
    end
end
