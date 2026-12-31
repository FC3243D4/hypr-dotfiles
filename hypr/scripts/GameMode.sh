#!/usr/bin/env bash
# GameMode.sh
# Toggles "game mode": stops background services that compete for CPU/GPU/RAM,
# silences notifications, and disables hypridle so the screen doesn't lock/dim
# mid-game. Run again to revert everything.

usage() {
    cat << EOF
Usage: ./GameMode.sh [OPTION]

Options:
    --polkit            Runs using a polkit agent to avoid needing a terminal window (e.g. when launched from a keybind)
    --no-polkit         Runs without a polkit agent (e.g. when launched from a terminal)
    --help              Show this help message
EOF
}

# unit -> label of the GameModeProcesses entry it came from, used for the
# notification text.
declare -A unitLabels=()

# Prints "user" or "system" on stdout if the unit exists in that scope, empty (and exit 1) otherwise.
unit_scope() {
    if systemctl --user cat "$1" >/dev/null 2>&1; then
        echo "user"
    elif systemctl cat "$1" >/dev/null 2>&1; then
        echo "system"
    else
        return 1
    fi
}

# Returns 0 when the unit is currently active (running), 1 otherwise.
unit_is_active() {
    if systemctl --user cat "$1" >/dev/null 2>&1; then
        systemctl --user is-active "$1" >/dev/null 2>&1
    else
        systemctl is-active "$1" >/dev/null 2>&1
    fi
}


# Writes a default GameModeProcesses file the first time GameMode runs, so the
# script is usable out of the box and self-documenting.
create_default_processes_file() {
    cat > "${gameModeProcessesFile}" << 'EOF'
# GameMode process list
#
# One entry per line. Blank lines and lines starting with # are ignored.
# Trailing "# comment" after an entry is also stripped.
#
# Five entry types are supported:
#
#   unit:label:unit1,unit2,...
#       systemd units (user- or system-scope, auto-detected). Comma-separated,
#       no spaces. This is the original behaviour — the whole unit gets
#       stopped/started, e.g. the entire docker daemon. Only units that were
#       actually running when game mode was enabled are started back up; a
#       unit that was already off stays off.
#
#   docker:label:container1,container2,...
#       Plain containers, stopped/started directly by name via
#       `docker stop`/`docker start` — works regardless of how the
#       container was created, but doesn't recreate anything, so this is
#       only for containers you don't need `compose up` semantics for.
#
#   compose:label:/absolute/path/to/docker-compose.yml:service1,service2,...
#       Containers managed by a specific compose file, stopped/started via
#       `docker compose -f <file> stop/start <service>`. Use this for
#       containers that live in a stack with other services you want left
#       running, or where the compose file's env/network context matters.
#
#   strata:label            (uses the `strata` command)
#   strata:label:/absolute/path/to/Strata   (source checkout, no `strata` command)
#       Stops the Strata server, and restarts it afterwards only if it was
#       running when game mode was enabled.
#
#   lmstudio:label
#   lmstudio:label:model-id:context-length
#       Stops the LM Studio server and unloads all models. Restarts the server
#       only if it was running; with a model-id it also reloads that model.
#
# label is just what shows up in the notification text.
#
# Examples:
unit:docker daemon:docker.socket,docker.service
unit:ollama:ollama.service
unit:waybar:waybar.service
strata:Strata
lmstudio:LM Studio
unit:Hermes Agent:hermes-gateway.service
# compose:odysseus:/home/fc3243d4/odysseus/docker-compose.yml:app,worker
# docker:comfyui:comfyui-container
EOF
}

variables_initialization() {
    gameModeLocation="${HOME}/.config/hypr/scripts/gamemode_status"
    previousPowerProfile="${HOME}/.config/hypr/scripts/power_profile"
    notif="$HOME/.local/share/icons/breeze-dark-accent/apps/scalable/gaming.svg"
    gameModeProcessesFile="${HOME}/.config/hypr/scripts/GameModeProcesses"
    mkdir -p "${HOME}/.config/hypr/scripts"
    gameModeUnits=""              # system-scope systemd units
    gameModeUserUnits=""          # user-scope systemd units
    gameModeDockerContainers=""   # plain containers (docker stop/start by name)
    gameModeComposeFiles=()       # parallel array: compose file per compose entry
    gameModeComposeServices=()    # parallel array: space-separated services per compose entry
    gameModeNonSystemdLabels=""   # docker/compose labels, stopped and started unconditionally
    gameModeStoppedLabels=""      # labels of what game mode actually stopped
    gameModeRestoredLabels=""     # labels of what game mode actually started back up
    unitLabels=()
    unitStateFile="${HOME}/.config/hypr/scripts/gamemode_unit_state"   # units running before game mode
    aiStateFile="${HOME}/.config/hypr/scripts/gamemode_ai_state"   # what was running before
    strataEnabled=false
    strataDir=""
    strataLabel=""
    lmsEnabled=false
    lmsSpec=""
    lmsLabel=""
    # Keybinds often get a shorter PATH than your shell.
    PATH="${PATH}:${HOME}/.local/bin:${HOME}/.lmstudio/bin"

    # Create the status file if it doesn't exist, defaulting to "false" (game mode off).
    if [ ! -f "${gameModeLocation}" ]; then
        echo "false" > "${gameModeLocation}"
    fi

    # Populates current state
    currentState=$(cat "${gameModeLocation}" 2>/dev/null || echo "false")

    # Create the processes file with sane defaults on first run.
    if [ ! -f "${gameModeProcessesFile}" ]; then
        create_default_processes_file
    fi

    # Parse the processes file into the unit/docker/compose lists above.
    while IFS= read -r line || [ -n "$line" ]; do
        line="${line%%#*}"                                   # strip comments
        line="$(echo "$line" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"  # trim
        [ -z "$line" ] && continue

        entryType="${line%%:*}"
        rest="${line#*:}"
        label="${rest%%:*}"
        rest="${rest#*:}"

        case "$entryType" in
            unit)
                units="$rest"
                IFS=',' read -ra unit_list <<< "$units"
                for u in "${unit_list[@]}"; do
                    scope=$(unit_scope "$u")
                    case "$scope" in
                        user)
                            gameModeUserUnits="${gameModeUserUnits}${gameModeUserUnits:+ }$u"
                            ;;
                        system)
                            gameModeUnits="${gameModeUnits}${gameModeUnits:+ }$u"
                            ;;
                    esac
                    unitLabels["$u"]="$label"
                done
                ;;
            docker)
                containers="${rest//,/ }"
                gameModeDockerContainers="${gameModeDockerContainers}${gameModeDockerContainers:+ }${containers}"
                gameModeNonSystemdLabels="${gameModeNonSystemdLabels}${gameModeNonSystemdLabels:+, }$label"
                ;;
            compose)
                composeFile="${rest%%:*}"
                services="${rest#*:}"
                if [ -f "$composeFile" ]; then
                    gameModeComposeFiles+=("$composeFile")
                    gameModeComposeServices+=("${services//,/ }")
                    gameModeNonSystemdLabels="${gameModeNonSystemdLabels}${gameModeNonSystemdLabels:+, }$label"
                else
                    echo "GameMode: compose file not found, skipping '$label': $composeFile" >&2
                fi
                ;;
            strata|lmstudio)
                [ "$rest" = "$label" ] && rest=""             # no third field
                if [ "$entryType" = "strata" ]; then
                    strataEnabled=true
                    strataDir="$rest"
                    strataLabel="$label"
                else
                    lmsEnabled=true
                    lmsSpec="$rest"
                    lmsLabel="$label"
                fi
                ;;
            *)
                echo "GameMode: unknown entry type '$entryType' in ${gameModeProcessesFile}, skipping" >&2
                ;;
        esac
    done < "${gameModeProcessesFile}"
}

# Start the notification inhibition for the current desktop environment, if supported, disabling notifications while game mode is active. This is a best-effort attempt, and may not work in all DEs.
enable_notif_inhibit() {
    if [ "$XDG_CURRENT_DESKTOP" = "Hyprland" ]; then
        swaync-client --dnd-on >/dev/null 2>&1
    elif [ "$XDG_CURRENT_DESKTOP" = "KDE" ]; then
        for app in coolercontrol plasma_workspace powerdevil networkmanagement; do
            kwriteconfig6 --file plasmanotifyrc --group "Applications" --group "$app" --key "ShowInDoNotDisturbMode" true >/dev/null 2>&1
        done
        qdbus6 org.kde.plasmashell /org/kde/osdService org.kde.osdService.dndEnabled true >/dev/null 2>&1
    fi
}

# Stop the notification inhibition for the current desktop environment, if supported, re-enabling notifications after game mode is disabled. This is a best-effort attempt, and may not work in all DEs.
disable_notif_inhibit() {
    if [ "$XDG_CURRENT_DESKTOP" = "Hyprland" ]; then
        swaync-client --dnd-off >/dev/null 2>&1
    elif [ "$XDG_CURRENT_DESKTOP" = "KDE" ]; then
        qdbus6 org.kde.plasmashell /org/kde/osdService org.kde.osdService.dndEnabled false >/dev/null 2>&1
    fi
}

# Docker/compose helpers. These run as the invoking user (assumes the user is
# in the `docker` group, which is required for the `docker` CLI to work
# without sudo in the first place) — no polkit/sudo variant needed.
stop_docker_workloads() {
    if [ -n "$gameModeDockerContainers" ]; then
        docker stop $gameModeDockerContainers >/dev/null 2>&1
    fi
    for i in "${!gameModeComposeFiles[@]}"; do
        docker compose -f "${gameModeComposeFiles[$i]}" stop ${gameModeComposeServices[$i]} >/dev/null 2>&1
    done
}

start_docker_workloads() {
    if [ -n "$gameModeDockerContainers" ]; then
        docker start $gameModeDockerContainers >/dev/null 2>&1
    fi
    for i in "${!gameModeComposeFiles[@]}"; do
        docker compose -f "${gameModeComposeFiles[$i]}" start ${gameModeComposeServices[$i]} >/dev/null 2>&1
    done
}

# Local AI helpers (Strata, LM Studio). Both run as your user, so no root needed.
strata_cmd() {
    if [ -n "$strataDir" ]; then
        (cd "$strataDir" && python3 strata.py "$@")
    else
        strata "$@"
    fi
}

strata_running() {
    pgrep -u "$USER" -f 'serve[/.]server|strata(\.py)? serve' >/dev/null
}

stop_ai_workloads() {
    : > "$aiStateFile"
    gameModeAiStoppedLabels=""

    if [ "$strataEnabled" = true ] && strata_running; then
        echo "strata" >> "$aiStateFile"
        gameModeAiStoppedLabels="${gameModeAiStoppedLabels}${gameModeAiStoppedLabels:+, }${strataLabel:-Strata}"
        strata_cmd launch --stop >/dev/null 2>&1
        sleep 2
        # Fallback for servers started another way (e.g. setup.sh): SIGTERM
        if strata_running; then
            pkill -u "$USER" -f 'serve[/.]server|strata(\.py)? serve'
        fi
    fi

    if [ "$lmsEnabled" = true ] && command -v lms >/dev/null; then
        if lms server status 2>&1 | grep -qi 'is running'; then
            echo "lmstudio" >> "$aiStateFile"
            gameModeAiStoppedLabels="${gameModeAiStoppedLabels}${gameModeAiStoppedLabels:+, }${lmsLabel:-LM Studio}"
            lms server stop >/dev/null 2>&1
        fi
        # Unload even if the server is off: the GUI can hold a model in VRAM.
        # Skipped when nothing of LM Studio is running, so it isn't woken up.
        if pgrep -u "$USER" -f 'lm-studio|LM Studio|llmster|\.lmstudio' >/dev/null; then
            lms unload --all >/dev/null 2>&1
        fi
    fi
}

start_ai_workloads() {
    if [ "$strataEnabled" = true ] && grep -qx "strata" "$aiStateFile" 2>/dev/null; then
        gameModeRestoredLabels="${gameModeRestoredLabels}${gameModeRestoredLabels:+, }${strataLabel:-Strata}"
        # Detached, because loading the model can take a while
        strata_cmd launch --yes --no-tui >"${aiStateFile}.strata.log" 2>&1 &
    fi

    if [ "$lmsEnabled" = true ] && grep -qx "lmstudio" "$aiStateFile" 2>/dev/null; then
        gameModeRestoredLabels="${gameModeRestoredLabels}${gameModeRestoredLabels:+, }${lmsLabel:-LM Studio}"
        (
            lms server start
            if [ -n "$lmsSpec" ]; then
                model="${lmsSpec%%:*}"
                context="${lmsSpec#*:}"
                if [ "$context" != "$lmsSpec" ]; then
                    lms load "$model" --context-length "$context" -y
                else
                    lms load "$model" -y
                fi
            fi
        ) >"${aiStateFile}.lms.log" 2>&1 &
    fi
}

# Records which listed units were actually running before stopping them, so
# game mode only starts back what it really stopped: a unit that was already
# off stays off after the toggle.
record_running_units() {
    : > "$unitStateFile"
    # stop_ai_workloads already recorded the AI workloads it stopped.
    gameModeStoppedLabels="${gameModeAiStoppedLabels}"
    declare -A labelSeen=()
    for u in $gameModeUnits $gameModeUserUnits; do
        if unit_is_active "$u"; then
            if systemctl --user cat "$u" >/dev/null 2>&1; then
                echo "user $u" >> "$unitStateFile"
            else
                echo "system $u" >> "$unitStateFile"
            fi
            label="${unitLabels[$u]}"
            if [ -n "$label" ] && [ -z "${labelSeen[$label]:-}" ]; then
                labelSeen["$label"]=1
                gameModeStoppedLabels="${gameModeStoppedLabels}${gameModeStoppedLabels:+, }$label"
            fi
        fi
    done
    if [ -n "$gameModeNonSystemdLabels" ]; then
        gameModeStoppedLabels="${gameModeStoppedLabels}${gameModeStoppedLabels:+, }${gameModeNonSystemdLabels}"
    fi
}

# Fills gameModeStartUnits / gameModeStartUserUnits with the units that were
# running when game mode was enabled. If the state file is missing entirely
# (game mode turned on by another route), falls back to the whole list.
resolve_units_to_restore() {
    gameModeStartUnits=""
    gameModeStartUserUnits=""
    gameModeRestoredLabels=""
    declare -A labelSeen=()

    if [ -f "$unitStateFile" ]; then
        while read -r scope u; do
            [ -z "$u" ] && continue
            if [ "$scope" = user ]; then
                gameModeStartUserUnits="${gameModeStartUserUnits}${gameModeStartUserUnits:+ }$u"
            else
                gameModeStartUnits="${gameModeStartUnits}${gameModeStartUnits:+ }$u"
            fi
            label="${unitLabels[$u]}"
            if [ -n "$label" ] && [ -z "${labelSeen[$label]:-}" ]; then
                labelSeen["$label"]=1
                gameModeRestoredLabels="${gameModeRestoredLabels}${gameModeRestoredLabels:+, }$label"
            fi
        done < "$unitStateFile"
    else
        for u in $gameModeUnits $gameModeUserUnits; do
            if systemctl --user cat "$u" >/dev/null 2>&1; then
                gameModeStartUserUnits="${gameModeStartUserUnits}${gameModeStartUserUnits:+ }$u"
            else
                gameModeStartUnits="${gameModeStartUnits}${gameModeStartUnits:+ }$u"
            fi
            label="${unitLabels[$u]}"
            if [ -n "$label" ] && [ -z "${labelSeen[$label]:-}" ]; then
                labelSeen["$label"]=1
                gameModeRestoredLabels="${gameModeRestoredLabels}${gameModeRestoredLabels:+, }$label"
            fi
        done
    fi

    if [ -n "$gameModeNonSystemdLabels" ]; then
        gameModeRestoredLabels="${gameModeRestoredLabels}${gameModeRestoredLabels:+, }${gameModeNonSystemdLabels}"
    fi
}

# Polkit versions of the stop/start functions use pkexec to run systemctl as root. The user must have sudo privileges for the latter to work.
stop_services_polkit() {
    record_running_units
    if [ -n "$gameModeUnits" ]; then
        pkexec systemctl stop $gameModeUnits >/dev/null 2>&1
    fi
    if [ -n "$gameModeUserUnits" ]; then
        systemctl --user stop $gameModeUserUnits >/dev/null 2>&1
    fi
    stop_docker_workloads
}

start_services_polkit() {
    resolve_units_to_restore
    if [ -n "$gameModeStartUnits" ]; then
        pkexec systemctl start $gameModeStartUnits >/dev/null 2>&1
    fi
    if [ -n "$gameModeStartUserUnits" ]; then
        systemctl --user start $gameModeStartUserUnits >/dev/null 2>&1
    fi
    start_docker_workloads
}

# No-polkit versions of the stop/start functions use sudo to run systemctl as root. The user must have sudo privileges for these to work.
stop_services_no_polkit() {
    record_running_units
    if [ -n "$gameModeUnits" ]; then
        sudo systemctl stop $gameModeUnits >/dev/null 2>&1
    fi
    if [ -n "$gameModeUserUnits" ]; then
        systemctl --user stop $gameModeUserUnits >/dev/null 2>&1
    fi
    stop_docker_workloads
}

start_services_no_polkit() {
    resolve_units_to_restore
    if [ -n "$gameModeStartUnits" ]; then
        sudo systemctl start $gameModeStartUnits >/dev/null 2>&1
    fi
    if [ -n "$gameModeStartUserUnits" ]; then
        systemctl --user start $gameModeStartUserUnits >/dev/null 2>&1
    fi
    start_docker_workloads
}


main() {

    if [ "$1" != "polkit" ] && [ "$1" != "no-polkit" ]; then
        echo "invalid argument: $1"
        exit 1
    fi

    variables_initialization
    if [ "${currentState}" = "false" ]; then
        echo "true" > "${gameModeLocation}"
        echo "$(powerprofilesctl get)" > "${previousPowerProfile}"
        powerprofilesctl set performance

        if [ "$XDG_CURRENT_DESKTOP" = "Hyprland" ]; then
            hyprctl reload >/dev/null 2>&1
            if pgrep -x "hypridle" >/dev/null; then
                pkill hypridle
            fi
        fi

        stop_ai_workloads

        if [ "$1" = "polkit" ]; then
            stop_services_polkit
        elif [ "$1" = "no-polkit" ]; then
            stop_services_no_polkit
        fi

        awww kill

        if [ -n "$gameModeStoppedLabels" ]; then
            notify-send -e -u low -i "$notif" "Gamemode: enabled" "${gameModeStoppedLabels} off"
        else
            notify-send -e -u low -i "$notif" "Gamemode: enabled" "no listed service was running"
        fi
        sleep 10 && enable_notif_inhibit
    else
        disable_notif_inhibit
        echo "false" > "${gameModeLocation}"
        powerprofilesctl set "$(cat "${previousPowerProfile}")"

        if [ "$XDG_CURRENT_DESKTOP" = "Hyprland" ]; then
            hyprctl reload >/dev/null 2>&1
            if ! pgrep -x "hypridle" >/dev/null; then
                hypridle &
            fi
            awww-daemon &
        elif [ "$XDG_CURRENT_DESKTOP" = "KDE" ]; then
            awww-daemon --layer bottom &
        fi

        if [ "$1" = "polkit" ]; then
            start_services_polkit
        elif [ "$1" = "no-polkit" ]; then
            start_services_no_polkit
        fi

        start_ai_workloads

        $HOME/.config/WallpaperChanger/WallpaperApplicator.sh random

        if [ -n "$gameModeRestoredLabels" ]; then
            notify-send -e -u low -i "$notif" "Gamemode: disabled" "${gameModeRestoredLabels} on"
        else
            notify-send -e -u low -i "$notif" "Gamemode: disabled" "nothing to restart"
        fi
    fi
}

case "$1" in
    --polkit)
        main "polkit"
        ;;
    --no-polkit)
        main "no-polkit"
        ;;
    --help)
        usage
        exit 0
        ;;
    *)
        echo "Invalid option: $1"
        usage
        exit 1
        ;;
esac