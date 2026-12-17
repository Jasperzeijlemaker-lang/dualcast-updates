#!/bin/bash
# DualCast stick setup. Runs once on first boot (and can be re-run safely).
# Turns a fresh Ubuntu Server 24.04 into a box that only runs the DualCast receiver.
set -u
LOG=/var/log/dualcast-setup.log
exec > >(tee -a "$LOG") 2>&1
REPO="https://raw.githubusercontent.com/Jasperzeijlemaker-lang/dualcast-updates/main/linux"
U=dualcast
H=/home/$U
echo "== DualCast setup $(date)"

say() { echo; echo ">>> $*"; }

say "Waiting for the internet"
for i in $(seq 1 120); do
  curl -fsI https://raw.githubusercontent.com >/dev/null 2>&1 && break
  echo "  not online yet ($i)..."; sleep 5
done

say "Installing the video, display and network parts (5-15 minutes)"
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a
# intel-media-va-driver lives in "universe": make sure it's on.
if [ -f /etc/apt/sources.list.d/ubuntu.sources ]; then
  sed -i 's/^Components:.*/Components: main restricted universe multiverse/' /etc/apt/sources.list.d/ubuntu.sources
fi
for try in 1 2 3; do
  apt-get update && apt-get install -y --no-install-recommends \
    sway swaybg libgl1-mesa-dri libegl-mesa0 libgles2 libgbm1 dbus-user-session \
    gstreamer1.0-tools gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-plugins-bad \
    gstreamer1.0-libav gstreamer1.0-gl gstreamer1.0-gtk3 gstreamer1.0-alsa \
    python3-gi python3-gi-cairo gir1.2-gtk-3.0 gir1.2-gstreamer-1.0 gir1.2-gst-plugins-base-1.0 \
    gir1.2-gdkpixbuf-2.0 python3-zeroconf \
    intel-media-va-driver vainfo libva-drm2 fonts-dejavu-core iw wireless-regdb curl && break
  echo "  install failed, retrying in 20 s"; sleep 20
done

say "Installing the DualCast receiver"
mkdir -p /opt/dualcast /etc/dualcast/sway.d
for try in 1 2 3 4 5; do
  curl -fsSL "$REPO/receiver.py?t=$(date +%s)" -o /opt/dualcast/receiver.py.new && break; sleep 5
done
if python3 -c "import ast,sys; ast.parse(open('/opt/dualcast/receiver.py.new').read())" 2>/dev/null; then
  mv /opt/dualcast/receiver.py.new /opt/dualcast/receiver.py
fi
chmod 755 /opt/dualcast/receiver.py

cat > /opt/dualcast/run.sh <<'EOF'
#!/bin/bash
# Keeps the receiver running; it exits after installing an update and comes straight back.
# Stop when our screen manager is gone (a newer one starts its own copy).
while [ -z "${SWAYSOCK:-}" ] || [ -S "$SWAYSOCK" ]; do
  /usr/bin/python3 /opt/dualcast/receiver.py >> "$HOME/dualcast.log" 2>&1
  sleep 2
  if [ "$(stat -c%s "$HOME/dualcast.log" 2>/dev/null || echo 0)" -gt 5000000 ]; then
    tail -c 2000000 "$HOME/dualcast.log" > "$HOME/dualcast.log.tmp" && mv "$HOME/dualcast.log.tmp" "$HOME/dualcast.log"
  fi
done
EOF
chmod 755 /opt/dualcast/run.sh

cat > /opt/dualcast/start-sway.sh <<'EOF'
#!/bin/bash
# Start the screen manager. If the graphics driver refuses, fall back to software drawing.
[ -f /etc/dualcast/env ] && . /etc/dualcast/env
start=$(date +%s)
sway > "$HOME/sway.log" 2>&1
if [ $(( $(date +%s) - start )) -lt 15 ] && [ -z "${WLR_RENDERER:-}" ]; then
  echo "sway stopped early; trying software drawing" >> "$HOME/sway.log"
  pkill -u "$USER" -f /opt/dualcast/run.sh; pkill -u "$USER" -f /opt/dualcast/receiver.py
  export WLR_RENDERER=pixman DUALCAST_SINK=sw
  exec sway >> "$HOME/sway.log" 2>&1
fi
EOF
chmod 755 /opt/dualcast/start-sway.sh
chown -R $U:$U /opt/dualcast

say "Setting up the screens"
mkdir -p $H/.config/sway
cat > $H/.config/sway/config <<'EOF'
# DualCast: one full-screen window per monitor, nothing else.
default_border none
default_floating_border none
hide_edge_borders both
focus_follows_mouse no
seat * hide_cursor 300
output * bg #000000 solid_color
for_window [title="^DualCast-"] border none
include /etc/dualcast/sway.d/*
exec /opt/dualcast/run.sh
EOF
chown -R $U:$U $H/.config
usermod -aG video,render,input,audio $U

cat > $H/.bash_profile <<'EOF'
# DualCast: on the first screen, wait for setup to finish, then start DualCast.
if [ "$(tty)" = "/dev/tty1" ] && [ -z "${WAYLAND_DISPLAY:-}" ]; then
  while [ ! -f /opt/dualcast/.ready ]; do
    clear
    echo "  DualCast is finishing setup. This takes 5-15 minutes, then this screen restarts by itself."
    echo
    tail -n 18 /var/log/dualcast-setup.log 2>/dev/null
    sleep 5
  done
  exec /opt/dualcast/start-sway.sh
fi
EOF
chown $U:$U $H/.bash_profile

say "Logging in automatically"
mkdir -p /etc/systemd/system/getty@tty1.service.d
cat > /etc/systemd/system/getty@tty1.service.d/autologin.conf <<EOF
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin $U --noclear %I \$TERM
EOF

say "Keeping Wi-Fi awake (no power saving, so video stays smooth)"
cat > /etc/systemd/system/dualcast-wifi-awake.service <<'EOF'
[Unit]
Description=DualCast: turn off Wi-Fi power saving
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
ExecStart=/bin/sh -c 'for d in /sys/class/net/wl*; do [ -e "$d" ] && iw dev "$(basename "$d")" set power_save off; done; true'
[Install]
WantedBy=multi-user.target
EOF
systemctl enable dualcast-wifi-awake.service

say "Quiet, fast boot"
sed -i 's/^GRUB_TIMEOUT_STYLE=.*/GRUB_TIMEOUT_STYLE=hidden/; s/^GRUB_TIMEOUT=.*/GRUB_TIMEOUT=0/' /etc/default/grub
sed -i 's/^GRUB_CMDLINE_LINUX_DEFAULT=.*/GRUB_CMDLINE_LINUX_DEFAULT="quiet loglevel=3"/' /etc/default/grub
update-grub || true
# Don't wait 2 minutes at boot for a network cable that isn't plugged in.
systemctl disable systemd-networkd-wait-online.service 2>/dev/null || true
systemctl mask systemd-networkd-wait-online.service 2>/dev/null || true

say "Checking the video chip"
sudo -u $U vainfo 2>&1 | grep -iE "driver|HEVC|VAProfileH264Main" | head -8 || true
gst-inspect-1.0 vah265dec >/dev/null 2>&1 && echo "  Intel video decoding: ready" || echo "  Intel video decoding: not found (software decoding will be used)"

# Only finish if everything is really there; otherwise this runs again in 30 s.
command -v sway >/dev/null || { echo "!! sway missing, will retry"; exit 1; }
[ -s /opt/dualcast/receiver.py ] || { echo "!! receiver missing, will retry"; exit 1; }
python3 -c "import gi; gi.require_version('Gtk','3.0'); gi.require_version('Gst','1.0'); from gi.repository import Gtk, Gst" || { echo "!! GTK/GStreamer missing, will retry"; exit 1; }

touch /opt/dualcast/.ready
systemctl disable dualcast-setup.service 2>/dev/null || true
say "All done. Starting DualCast."
systemctl daemon-reload
systemctl restart getty@tty1.service
