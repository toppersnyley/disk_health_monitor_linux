#!/bin/sh
# Install (default) or remove (--uninstall) the disk health monitor. Run as root.
set -eu
cd "$(dirname "$0")"
NAME=disk-health-monitor
LIB=/usr/local/lib/$NAME
DESKTOP=org.diskhealth.Monitor.desktop

[ "$(id -u)" = 0 ] || { echo "Please run as root: sudo $0 $*" >&2; exit 1; }
has() { command -v "$1" >/dev/null 2>&1; }

stop_service() {
    if [ -d /run/systemd/system ]; then
        systemctl disable --now $NAME 2>/dev/null || true
    elif has rc-service; then
        rc-service $NAME stop 2>/dev/null || true
        rc-update del $NAME default 2>/dev/null || true
    fi
}

if [ "${1:-}" = --uninstall ]; then
    stop_service
    rm -rf "$LIB" /var/lib/$NAME /run/$NAME
    rm -f /usr/local/bin/disk-health-collector /usr/local/bin/disk-health-tray \
        /etc/systemd/system/$NAME.service /etc/init.d/$NAME \
        /etc/xdg/autostart/$DESKTOP /usr/share/applications/$DESKTOP
    [ ! -d /run/systemd/system ] || systemctl daemon-reload
    echo "Removed. (Quit the tray icon via its menu if it is still running.)"
    exit 0
fi

missing=
has smartctl || missing="$missing smartctl"
has python3 || missing="$missing python3"
if has python3; then
    python3 -c 'import gi; gi.require_version("Gtk", "3.0")' 2>/dev/null || missing="$missing python-gobject/GTK3"
    python3 -c 'import gi; gi.require_version("XApp", "1.0")' 2>/dev/null || missing="$missing XApp"
fi
if [ -n "$missing" ]; then
    echo "Missing:$missing. Install the requirements, then run this again:" >&2
    if has apt; then echo "  apt install smartmontools python3-gi gir1.2-gtk-3.0 gir1.2-xapp-1.0"
    elif has dnf; then echo "  dnf install smartmontools python3-gobject gtk3 xapps"
    elif has pacman; then echo "  pacman -S smartmontools python-gobject gtk3 xapp"
    elif has apk; then echo "  apk add smartmontools python3 py3-gobject3 gtk+3.0 xapp"
    else echo "  smartmontools, Python 3 with PyGObject, GTK 3, XApp (with introspection data)"
    fi >&2
    exit 1
fi

stop_service
rm -rf "$LIB"
install -d "$LIB/diskhealth" "$LIB/icons" /usr/local/bin /etc/xdg/autostart /usr/share/applications
install -m 644 diskhealth/*.py "$LIB/diskhealth/"
install -m 644 icons/*.svg "$LIB/icons/"
for part in collector tray; do
    cat > /usr/local/bin/disk-health-$part <<EOF
#!/usr/bin/python3 -I
import sys
sys.path.insert(0, "$LIB")
from diskhealth.$part import main
main()
EOF
    chmod 755 /usr/local/bin/disk-health-$part
done
install -m 644 packaging/$DESKTOP /etc/xdg/autostart/
install -m 644 packaging/$DESKTOP /usr/share/applications/

if [ -d /run/systemd/system ]; then
    install -m 644 packaging/$NAME.service /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now $NAME
elif has rc-service; then
    install -m 755 packaging/$NAME.openrc /etc/init.d/$NAME
    rc-update add $NAME default
    rc-service $NAME start
else
    echo "No systemd or OpenRC found: start /usr/local/bin/disk-health-collector as root at boot." >&2
fi
echo "Installed. The icon appears at your next login, or start it now (as your normal user):"
echo "  disk-health-tray &"
