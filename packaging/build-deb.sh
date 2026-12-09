#!/bin/sh
set -eu
project=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
out=${1:-"$project/dist"}
mkdir -p "$out"
temp=$(mktemp -d)
trap 'rm -rf -- "$temp"' EXIT HUP INT TERM
chmod 755 "$temp"
install -d "$temp/DEBIAN" "$temp/usr/bin" "$temp/usr/lib/codex-phone" "$temp/usr/lib/systemd/user"
cat > "$temp/DEBIAN/control" <<'CONTROL'
Package: codex-phone
Version: 0.2.7
Section: devel
Priority: optional
Architecture: all
Depends: python3 (>= 3.8), libsecret-tools
Recommends: gnome-keyring
Maintainer: Codex Remote maintainers
Description: Ubuntu connector for the self-hosted Codex Remote console
 Pairs a workstation with a relay and runs managed Codex App Server sessions
 in locally registered projects.
CONTROL
cat > "$temp/usr/bin/codex-phone" <<'WRAPPER'
#!/bin/sh
exec /usr/bin/python3 /usr/lib/codex-phone/connector.py "$@"
WRAPPER
chmod 755 "$temp/usr/bin/codex-phone"
install -m 644 "$project/connector.py" "$temp/usr/lib/codex-phone/connector.py"
install -m 755 "$project/desktop_approval.py" "$temp/usr/lib/codex-phone/desktop_approval.py"
install -m 644 "$project/file_agent.py" "$project/transfers.py" "$temp/usr/lib/codex-phone/"
install -d "$temp/usr/share/codex-phone/skills/codex-phone-files"
install -m 644 "$project/skills/codex-phone-files/SKILL.md" "$temp/usr/share/codex-phone/skills/codex-phone-files/"
install -m 644 "$project/packaging/codex-phone.service" "$temp/usr/lib/systemd/user/"
dpkg-deb --root-owner-group --build "$temp" "$out/codex-phone_0.2.7_all.deb"
