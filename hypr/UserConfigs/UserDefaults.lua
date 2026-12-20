-- These two are for UserKeybinds.conf & Waybar Modules

-- This is a file where you put your own default apps, default search Engine etc

-- Set your default editor here uncomment and reboot to take effect.
-- NOTE, this will be automatically uncommented if you select neovim or vim to your default editor
hl.env("EDITOR", "nano") -- default editor

term = "kitty" -- Terminal
files = "dolphin" -- File Manager

-- Default Search Engine for ROFI Search (SUPER S)
Search_Engine = "https://www.startpage.com/do/dsearch?q={}"

-- Primary display
hl.env("PRIMARY_DISPLAY", "x")

-- Displays that stay see-through while hyprlock is running (comma separated,
-- e.g. "HDMI-A-1,DP-3"). Everything that is neither PRIMARY_DISPLAY nor listed
-- here is switched off while the session is locked. Written by Install.sh /
-- Install-GUI.py; regenerate the backgrounds with ~/.config/hypr/scripts/LockDisplays.sh write
hl.env("XRAY_DISPLAYS", "")

-- Number of persistant workspaces
hl.env("PERSISTENT_WORKSPACES", 5)

-- Default Layout
hl.env("DEFAULT_LAYOUT", "master")