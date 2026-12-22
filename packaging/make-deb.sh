#!/bin/sh
# make-deb.sh - build the dsh-mu platform as a Debian package (systemd host).
#
#   sh packaging/make-deb.sh [-o OUTDIR] [--version X.Y.Z]
#
# Builds dist/dsh-mu_<version>-0_all.deb. The Alpine jail template (~140 MB) is
# still built on the target by `dsh-muctl install`; the host package contains
# only the control plane, gateway fragments, plugins and provider data.
set -eu

SRC=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
OUT="$SRC/dist"
VERSION=""
PKGNAME="dsh-mu"
DEB_REV="0"

while [ $# -gt 0 ]; do
	case "$1" in
		-o|--out) OUT="$2"; shift 2 ;;
		--version) VERSION="$2"; shift 2 ;;
		-h|--help) sed -n '2,12p' "$0"; exit 0 ;;
		*) echo "make-deb.sh: unknown argument: $1" >&2; exit 2 ;;
	esac
done

[ -n "$VERSION" ] || VERSION=$(cat "$SRC/VERSION")
say() { printf 'make-deb: %s\n' "$*"; }
die() { printf 'make-deb: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

have dpkg-deb || die "dpkg-deb not found (Debian/Ubuntu host or container required)"
mkdir -p "$OUT"

STAGE=$(mktemp -d "${TMPDIR:-/tmp}/dsh-mu-deb.XXXXXX")
trap 'rm -rf "$STAGE"' EXIT INT TERM
ROOT="$STAGE/root"
DEBIAN="$ROOT/DEBIAN"
mkdir -p "$DEBIAN"

install_file() { # install_file <mode> <src> <dest-inside-package>
	_dst="$ROOT$3"
	mkdir -p "$(dirname "$_dst")"
	install -m "$1" "$2" "$_dst"
}

install_file 0755 "$SRC/cli/dsh-muctl"           /usr/local/sbin/dsh-muctl
install_file 0755 "$SRC/jail/dsh-mu-jail"        /usr/local/sbin/dsh-mu-jail
install_file 0755 "$SRC/jail/dsh-mu-gateway-run" /usr/local/lib/dsh-mu/gateway-run.sh
install_file 0755 "$SRC/jail/smbd-run.sh"        /usr/local/lib/dsh-mu/smbd-run.sh
install_file 0644 "$SRC/jail/dsh-mu-probe.js"    /usr/local/lib/dsh-mu/probe/dsh-mu-probe.js
install_file 0644 "$SRC/jail/dsh-mu-musl-shim.js" /usr/local/lib/dsh-mu/probe/dsh-mu-musl-shim.js
install_file 0755 "$SRC/jail/dsh-mu-cgroup-init" /usr/local/sbin/dsh-mu-cgroup-init
install_file 0755 "$SRC/admin/dsh-mud"           /usr/local/sbin/dsh-mud
install_file 0644 "$SRC/cli/dshmuctl.py"         /usr/local/lib/dsh-mu/python/dshmuctl.py
install_file 0644 "$SRC/VERSION"                 /usr/local/lib/dsh-mu/python/VERSION
for f in "$SRC"/gateway/lua/*.lua; do
	install_file 0644 "$f" "/usr/local/lib/dsh-mu/lua/$(basename "$f")"
done
for f in "$SRC"/gateway/dsh-mu-*.conf; do
	install_file 0644 "$f" "/usr/local/lib/dsh-mu/nginx/$(basename "$f")"
done
if [ -x "$SRC/vendor/squashfuse/squashfuse" ]; then
	install_file 0755 "$SRC/vendor/squashfuse/squashfuse" \
		/usr/local/lib/dsh-mu/vendor/squashfuse/squashfuse
	[ -x "$SRC/vendor/squashfuse/fusermount3" ] && install_file 0755 \
		"$SRC/vendor/squashfuse/fusermount3" \
		/usr/local/lib/dsh-mu/vendor/squashfuse/fusermount3
	for lib in "$SRC"/vendor/squashfuse/lib/*; do
		[ -f "$lib" ] && install_file 0644 "$lib" \
			"/usr/local/lib/dsh-mu/vendor/squashfuse/lib/$(basename "$lib")"
	done
fi
install_file 0644 "$SRC/provider-catalog/catalog.json" \
	/usr/local/lib/dsh-mu/provider-catalog/catalog.json
install_file 0644 "$SRC/admin/index.html" /usr/local/lib/dsh-mu/admin/index.html
for f in "$SRC"/admin/*.css "$SRC"/admin/*.js; do
	[ -f "$f" ] && install_file 0644 "$f" "/usr/local/lib/dsh-mu/admin/$(basename "$f")"
done
if [ -d "$SRC/admin/fonts" ]; then
	for f in "$SRC"/admin/fonts/*; do
		[ -f "$f" ] && install_file 0644 "$f" "/usr/local/lib/dsh-mu/admin/fonts/$(basename "$f")"
	done
fi
install_file 0755 "$SRC/tools/purge-dsh-mu.sh" /usr/local/lib/dsh-mu/tools/purge-dsh-mu.sh
if [ -d "$SRC/plugins" ]; then
	for plug in "$SRC"/plugins/*/; do
		[ -d "$plug" ] || continue
		pname=$(basename "$plug")
		find "$plug" -type f | while read -r pf; do
			rel=${pf#"$plug"}
			install_file 0644 "$pf" "/usr/local/lib/dsh-mu/plugins/$pname/$rel"
		done
	done
fi
for f in "$SRC"/gateway/static/*; do
	[ -f "$f" ] || continue
	install_file 0644 "$f" "/usr/local/lib/dsh-mu/static/$(basename "$f")"
done
for f in "$SRC"/gateway/static/ext-kit/*; do
	[ -f "$f" ] || continue
	install_file 0644 "$f" "/usr/local/lib/dsh-mu/static/ext-kit/$(basename "$f")"
done
for f in "$SRC"/vendor/node-pty/*; do
	[ -f "$f" ] || continue
	install_file 0755 "$f" "/usr/local/lib/dsh-mu/vendor/node-pty/$(basename "$f")"
done
for f in "$SRC"/sql/*.sql; do
	[ -f "$f" ] || continue
	install_file 0644 "$f" "/usr/local/lib/dsh-mu/sql/$(basename "$f")"
done
for f in "$SRC"/gateway/static/ext-kit/fonts/*; do
	[ -f "$f" ] || continue
	install_file 0644 "$f" "/usr/local/lib/dsh-mu/static/ext-kit/fonts/$(basename "$f")"
done
for f in "$SRC"/tests/*; do
	[ -f "$f" ] || continue
	install_file 0644 "$f" "/usr/local/lib/dsh-mu/tests/$(basename "$f")"
done
for doc in README.md DELIVERY.md CHANGELOG.md; do
	[ -f "$SRC/$doc" ] && install_file 0644 "$SRC/$doc" "/usr/share/doc/dsh-mu/$doc"
done
if [ -d "$SRC/docs" ]; then
	for f in "$SRC"/docs/*.md; do
		[ -e "$f" ] || continue
		install_file 0644 "$f" "/usr/share/doc/dsh-mu/docs/$(basename "$f")"
	done
fi

cat > "$DEBIAN/control" <<CTRL
Package: $PKGNAME
Version: $VERSION-$DEB_REV
Section: admin
Priority: optional
Architecture: all
Depends: python3, util-linux, logrotate, curl, ca-certificates, openssl, nftables, openssh-client, procps, iproute2, systemd
Maintainer: dsh-mu maintainers <maintainers@dsh-mu.invalid>
Description: DeepSeek Harness multi-instance platform (gateway, jail runner, admin API)
 A unified gateway, per-instance jail runner and control plane for hosting
 multiple DeepSeek Harness instances. The Alpine jail templates are built on
 the target by dsh-muctl install.
CTRL

for script in postinst prerm postrm; do
	[ -f "$SRC/packaging/debian/$script" ] || die "missing packaging/debian/$script"
	install -m 0755 "$SRC/packaging/debian/$script" "$DEBIAN/$script"
done

target="$OUT/${PKGNAME}_${VERSION}-${DEB_REV}_all.deb"
say "packing $target (Debian package, all)"
dpkg-deb --build --root-owner-group "$ROOT" "$target" >/dev/null || die "dpkg-deb failed"
say "done: $target ($(du -h "$target" | awk '{print $1}'))"
say "install with: apt install $target   (or: dpkg -i $target)"
