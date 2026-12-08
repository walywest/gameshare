-- Hyprland 0.57 on the PC (CachyOS, RTX 5060 with nvidia-open). Lua config: 0.57 no
-- longer reads hyprland.conf. Checked with `Hyprland --verify-config`.
-- Palette, "eldritch":
--   abyss #0b1210  deep #111c19  surface #172622  teal #2f6f6a  tide #4fa39a
--   bone  #d8cfb8  parchment #a39b84  gold #b8a24a  blood #8a2b2b

hl.monitor({
    output   = "",
    mode     = "preferred",
    position = "auto",
    scale    = 1,
})

local terminal = "kitty"
local menu     = "rofi -show drun"
local browser  = "firefox"

-- NVIDIA, and toolkits on Wayland with X11 as the fallback
hl.env("LIBVA_DRIVER_NAME", "nvidia")
hl.env("__GLX_VENDOR_LIBRARY_NAME", "nvidia")
hl.env("NVD_BACKEND", "direct")
hl.env("ELECTRON_OZONE_PLATFORM_HINT", "auto")
hl.env("QT_QPA_PLATFORM", "wayland;xcb")
hl.env("SDL_VIDEODRIVER", "wayland,x11")
hl.env("XCURSOR_THEME", "Adwaita")
hl.env("XCURSOR_SIZE", "24")
hl.env("HYPRCURSOR_SIZE", "24")

hl.on("hyprland.start", function()
    hl.exec_cmd("dbus-update-activation-environment --systemd WAYLAND_DISPLAY XDG_CURRENT_DESKTOP")
    hl.exec_cmd("systemctl --user start hyprpolkitagent")
    hl.exec_cmd("waybar")
    hl.exec_cmd("swaync")
    hl.exec_cmd("hypridle")
    hl.exec_cmd("gsettings set org.gnome.desktop.interface color-scheme prefer-dark")
end)

hl.config({
    general = {
        gaps_in     = 4,
        gaps_out    = 10,
        border_size = 2,
        col = {
            active_border   = { colors = { "rgba(b8a24aee)", "rgba(4fa39aee)" }, angle = 45 },
            inactive_border = "rgba(172622cc)",
        },
        resize_on_border = true,
        allow_tearing    = false,
        layout           = "dwindle",
    },

    decoration = {
        rounding         = 6,
        active_opacity   = 1.0,
        inactive_opacity = 0.96,
        shadow = {
            enabled      = true,
            range        = 12,
            render_power = 3,
            color        = 0xaa000000,
        },
        blur = {
            enabled = true,
            size    = 4,
            passes  = 2,
        },
    },

    animations = {
        enabled = true,
    },

    dwindle = {
        preserve_split = true,
    },

    misc = {
        disable_hyprland_logo    = true,
        disable_splash_rendering = true,
        force_default_wallpaper  = 0,
        background_color         = "rgb(0b1210)",
    },

    input = {
        kb_layout     = "us",
        follow_mouse  = 1,
        sensitivity   = 0,
        accel_profile = "flat",
    },
})

hl.curve("tide", { type = "bezier", points = { {0.22, 1}, {0.36, 1} } })
hl.animation({ leaf = "windows",    enabled = true, speed = 4, bezier = "tide",    style = "popin 85%" })
hl.animation({ leaf = "border",     enabled = true, speed = 6, bezier = "default" })
hl.animation({ leaf = "fade",       enabled = true, speed = 4, bezier = "default" })
hl.animation({ leaf = "workspaces", enabled = true, speed = 4, bezier = "tide",    style = "slidefade 12%" })

-- Keys: the same as the homelab's (~/.config/hypr/hyprland.lua in its nix-config).
-- Apps the PC doesn't have yet fall back to what it has: kitty for foot, rofi for wofi,
-- firefox for Chrome; the file manager, bluetooth and network pickers need packages.
local mainMod = "SUPER"
local alt     = "ALT"
local fileManager = "kitty -e sh -c 'command -v yazi >/dev/null && exec yazi || exec $SHELL'"

hl.bind(alt .. " + Return", hl.dsp.exec_cmd(terminal))
hl.bind(alt .. " + Q",      hl.dsp.window.close())
hl.bind(mainMod .. " + M",  hl.dsp.exit())
hl.bind(alt .. " + E",      hl.dsp.exec_cmd(fileManager))
hl.bind(mainMod .. " + V",  hl.dsp.window.float({ action = "toggle" }))
hl.bind(alt .. " + SPACE",  hl.dsp.exec_cmd(menu))
hl.bind(alt .. " + B",      hl.dsp.exec_cmd("blueman-manager"))
hl.bind(mainMod .. " + N",  hl.dsp.exec_cmd("networkmanager_dmenu"))
hl.bind(alt .. " + G",      hl.dsp.exec_cmd(browser))
hl.bind(mainMod .. " + P",  hl.dsp.window.pseudo())

-- Window switcher
hl.bind("CTRL + SPACE", hl.dsp.exec_cmd("rofi -show window"))

-- Focus movement (vim-style)
hl.bind(alt .. " + l", hl.dsp.focus({ direction = "right" }))
hl.bind(alt .. " + h", hl.dsp.focus({ direction = "left" }))
hl.bind(alt .. " + k", hl.dsp.focus({ direction = "up" }))
hl.bind(alt .. " + j", hl.dsp.focus({ direction = "down" }))

-- Workspace switching and window moving
for i = 1, 10 do
    local key = i % 10
    hl.bind(alt .. " + " .. key,         hl.dsp.focus({ workspace = i }))
    hl.bind(alt .. " + SHIFT + " .. key, hl.dsp.window.move({ workspace = i }))
end

-- Special workspace (scratchpad)
hl.bind(alt .. " + S",         hl.dsp.workspace.toggle_special("magic"))
hl.bind(alt .. " + SHIFT + S", hl.dsp.window.move({ workspace = "special:magic" }))

-- Scroll through workspaces
hl.bind(mainMod .. " + mouse_down", hl.dsp.focus({ workspace = "e+1" }))
hl.bind(mainMod .. " + mouse_up",   hl.dsp.focus({ workspace = "e-1" }))

-- Move/resize windows with mouse
hl.bind(mainMod .. " + mouse:272", hl.dsp.window.drag(),   { mouse = true })
hl.bind(mainMod .. " + mouse:273", hl.dsp.window.resize(), { mouse = true })

-- Extras the homelab doesn't bind (no clash with the above)
hl.bind(mainMod .. " + F", hl.dsp.window.fullscreen())
hl.bind(mainMod .. " + L", hl.dsp.exec_cmd("loginctl lock-session"))
hl.bind(mainMod .. " + SHIFT + N", hl.dsp.exec_cmd("swaync-client -t -sw"))

-- Volume (up to 140 %, as on the homelab) and media keys, also on the lock screen
hl.bind("XF86AudioRaiseVolume", hl.dsp.exec_cmd("wpctl set-volume -l 1.4 @DEFAULT_AUDIO_SINK@ 5%+"), { locked = true, repeating = true })
hl.bind("XF86AudioLowerVolume", hl.dsp.exec_cmd("wpctl set-volume -l 1.4 @DEFAULT_AUDIO_SINK@ 5%-"), { locked = true, repeating = true })
hl.bind("XF86AudioMute",        hl.dsp.exec_cmd("wpctl set-mute @DEFAULT_AUDIO_SINK@ toggle"),     { locked = true })
hl.bind("XF86AudioMicMute",     hl.dsp.exec_cmd("wpctl set-mute @DEFAULT_AUDIO_SOURCE@ toggle"),   { locked = true })
hl.bind("XF86AudioPlay",        hl.dsp.exec_cmd("playerctl play-pause"), { locked = true })
hl.bind("XF86AudioPause",       hl.dsp.exec_cmd("playerctl play-pause"), { locked = true })
hl.bind("XF86AudioNext",        hl.dsp.exec_cmd("playerctl next"),       { locked = true })
hl.bind("XF86AudioPrev",        hl.dsp.exec_cmd("playerctl previous"),   { locked = true })

-- Ignore apps' maximize requests (tiling decides), as in the stock config
hl.window_rule({
    name           = "suppress-maximize-events",
    match          = { class = ".*" },
    suppress_event = "maximize",
})
