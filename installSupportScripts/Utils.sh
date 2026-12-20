#!/usr/bin/env bash
# Utils.sh — shared helpers for Install.sh / Update.sh / Install-GUI.py.
#
# Sourced, not executed. Everything here is side-effect free until called.
#
# Preset answers
# --------------
# A front end (Install-GUI.py, or you by hand) can answer the installer's
# questions in advance with DF_ANSWER_<KEY> environment variables, exactly like
# Wallpaper-changer's WC_ANSWER_<KEY> contract:
#
#   DF_ANSWER_PRIMARY_DISPLAY=HDMI-1        (name, or the 1-based menu number)
#   DF_ANSWER_WORKSPACES=5
#   DF_ANSWER_LAYOUT=master|dwindle|scrolling  (or the 1-based menu number)
#   DF_ANSWER_EDITOR=nano                    (or the 1-based menu number)
#   DF_ANSWER_SUSPEND=1|2                    (1 = no suspend, 2 = suspend after 20 min)
#   DF_ANSWER_WAYBAR_LAYOUT=1|2|3
#   DF_ANSWER_UPDATE_WALLPAPERS=y|n   (Update.sh's "update Wallpaper Changer too?" question)
#   DF_WALLPAPER_MODE=gui|cli|skip    (which Wallpaper-changer front end to run)
#
# An unset or invalid value falls back to asking on the terminal, so the plain
# CLI experience is unchanged.
# ---------------------------------------------------------------------------

_DOTFILES_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# ---------------------------------------------------------------------------
# ask_read: drop-in for `read` in the installer's questions. Usage:
#   ask_read KEY <the exact arguments you would give to read>
# If DF_ANSWER_<KEY> is set its value is used as the answer and nothing is
# asked; otherwise this is exactly `read ...`. The answer lands where read
# would put it: the named variable, or REPLY.
# ---------------------------------------------------------------------------
ask_read() {
    local presetVar="DF_ANSWER_$1"
    shift
    if [ -z "${!presetVar+x}" ]; then
        read "$@"
        return
    fi
    local answer="${!presetVar}" prompt="" target="REPLY" args=("$@") i
    for ((i = 0; i < ${#args[@]}; i++)); do
        case "${args[i]}" in
            -p) prompt="${args[i + 1]}"; ((i++)) ;;
            -n|-N|-t|-d|-i|-u) ((i++)) ;;
            -*) ;;
            *) target="${args[i]}" ;;
        esac
    done
    echo "${prompt}${answer}  (preset)"
    printf -v "$target" '%s' "$answer"
    REPLY="$answer"
}

# ---------------------------------------------------------------------------
# choose KEY RESULT_VAR PROMPT OPTION...
# Prints a numbered menu and stores the 1-based choice in RESULT_VAR.
# DF_ANSWER_<KEY> (a number, or one of the option names) skips the menu; an
# invalid preset is reported and the menu is shown instead.
# ---------------------------------------------------------------------------
choose() {
    local key="$1" target="$2" prompt="$3"; shift 3
    local options=("$@") idx presetVar="DF_ANSWER_$key"

    if [ -n "${!presetVar+x}" ]; then
        local preset="${!presetVar}"
        if [[ "$preset" =~ ^[0-9]+$ ]] && [ "$preset" -ge 1 ] && [ "$preset" -le "${#options[@]}" ]; then
            idx="$preset"
        else
            for ((i = 0; i < ${#options[@]}; i++)); do
                [ "$preset" = "${options[i]}" ] && idx=$((i + 1)) && break
            done
        fi
        if [ -n "$idx" ]; then
            echo "$prompt ${options[$((idx - 1))]}  (preset)"
            printf -v "$target" '%s' "$idx"
            REPLY="$idx"
            return 0
        fi
        echo "$key='$preset' is not a valid choice, asking instead." >&2
    fi

    for ((i = 0; i < ${#options[@]}; i++)); do
        printf '%d) %s\n' "$((i + 1))" "${options[i]}"
    done
    while :; do
        read -p "$prompt [1-${#options[@]}]: " idx
        if [[ "$idx" =~ ^[0-9]+$ ]] && [ "$idx" -ge 1 ] && [ "$idx" -le "${#options[@]}" ]; then
            echo "You chose: ${options[$((idx - 1))]}"
            break
        fi
        echo "Invalid choice, try again."
    done
    printf -v "$target" '%s' "$idx"
    REPLY="$idx"
    return 0
}

# ---------------------------------------------------------------------------
# A graphical session is available (needed before launching a Qt front end).
# ---------------------------------------------------------------------------
has_display() {
    [ -n "${DISPLAY:-}" ] || [ -n "${WAYLAND_DISPLAY:-}" ]
}

# ---------------------------------------------------------------------------
# wallpaper_changer_dir: the Wallpaper-changer checkout next to this repo.
# Matches any sibling folder that looks like a wallpaper changer (the repo is
# cloned as "Wallpaper-changer", but an existing folder such as
# "wallpaperChanger" is used instead of cloning a second copy). Falls back to
# cloning into "<parent>/Wallpaper-changer".
# ---------------------------------------------------------------------------
wallpaper_changer_dir() {
    if [ -n "${WALLPAPER_CHANGER_DIR:-}" ]; then
        echo "$WALLPAPER_CHANGER_DIR"
        return 0
    fi
    local parent="$(dirname "$_DOTFILES_DIR")" candidate
    for candidate in "$parent/Wallpaper-changer" "$parent/WallpaperChanger" \
                     "$parent/wallpaper-changer" "$parent/wallpaperChanger"; do
        [ -d "$candidate" ] && { echo "$candidate"; return 0; }
    done
    for candidate in "$parent"/*; do
        if [ -d "$candidate" ] && [[ "${candidate,,}" =~ wallpaper[-_]?changer ]]; then
            echo "$candidate"
            return 0
        fi
    done
    echo "$parent/Wallpaper-changer"
}

# ---------------------------------------------------------------------------
# run_wallpaper_changer ACTION...  (e.g. --install, --update-scripts)
# Prefers Wallpaper-changer's graphical installer when it exists, a display is
# available, and DF_WALLPAPER_MODE is not "cli". Falls back to Install-Linux.sh.
# ---------------------------------------------------------------------------
run_wallpaper_changer() {
    local action="${1:---install}"
    local dir; dir="$(wallpaper_changer_dir)"
    local mode="${DF_WALLPAPER_MODE:-auto}"
    local gui="$dir/Install-Linux-GUI.py"
    local cli="$dir/Install-Linux.sh"

    if [ "$mode" = "skip" ]; then
        echo "Wallpaper-changer step skipped (DF_WALLPAPER_MODE=skip)."
        return 0
    fi

    if [ ! -f "$cli" ] && [ ! -f "$gui" ]; then
        if [ -d "$dir/.git" ]; then
            echo "Wallpaper-changer already cloned at $dir — pulling latest."
            if ! git -C "$dir" pull --ff-only; then
                echo "Warning: git pull failed (local changes or diverged history?). Skipping update, using existing checkout."
            fi
        elif ! git clone https://github.com/FC3243D4/Wallpaper-changer "$dir"; then
            echo "Error: failed to clone Wallpaper-changer into $dir. Skipping install."
            return 1
        fi
    fi

    if [ ! -f "$cli" ] && [ ! -f "$gui" ]; then
        echo "Error: no Install-Linux.sh or Install-Linux-GUI.py in $dir — repo layout may have changed."
        return 1
    fi

    if [ "$mode" != "cli" ] && [ -f "$gui" ] && has_display && command -v python3 >/dev/null 2>&1; then
        echo "Running Wallpaper-changer's graphical installer ($gui)."
        echo "Finish that window before continuing — this step waits for it."
        (cd "$dir" && python3 "$gui" "$action") \
            || echo "Warning: Wallpaper-changer's graphical installer exited with an error."
        return 0
    fi

    if [ "$mode" = "gui" ]; then
        echo "Requested the graphical Wallpaper-changer installer, but it is not usable here"
        echo "($gui missing, no display, or python3 not found) — using Install-Linux.sh instead."
    fi

    chmod +x "$cli"
    (cd "$dir" && ./Install-Linux.sh "$action") \
        || echo "Warning: Wallpaper-changer's Install-Linux.sh exited with an error."
    return 0
}
