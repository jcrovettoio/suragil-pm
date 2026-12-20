#!/usr/bin/env bash
# Construye el paquete .deb de SurAgil.pm.
# Uso: scripts/build-deb.sh [versión]   (sin versión usa la de app/server.py)
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VER="${1:-$(grep -oP "^VERSION = '\K[^']+" "$ROOT/app/server.py")}"
VER="${VER#v}"
OUT="$ROOT/build"; PKG="$OUT/pkg"
rm -rf "$PKG"; mkdir -p "$PKG"
cp -a "$ROOT/packaging/debian/." "$PKG/"
install -d "$PKG/opt/suragil/static" "$PKG/usr/share/doc/suragil"
install -m 644 "$ROOT/app/server.py" "$PKG/opt/suragil/server.py"
install -m 644 "$ROOT/app/static/index.html" "$PKG/opt/suragil/static/index.html"
install -m 644 "$ROOT/README.md" "$PKG/opt/suragil/README.md"
install -m 644 "$ROOT/README.md" "$PKG/usr/share/doc/suragil/README.md"
install -m 644 "$ROOT/LICENSE" "$PKG/usr/share/doc/suragil/copyright"
sed -i "s/^Version: .*/Version: $VER/" "$PKG/DEBIAN/control"
sed -i "s/^Installed-Size: .*/Installed-Size: $(du -sk "$PKG" --exclude=DEBIAN | cut -f1)/" "$PKG/DEBIAN/control"
chmod 755 "$PKG/DEBIAN/postinst" "$PKG/DEBIAN/prerm" "$PKG/DEBIAN/postrm" "$PKG/usr/bin/suragil"
dpkg-deb --root-owner-group --build "$PKG" "$OUT/suragil_${VER}_all.deb" >/dev/null
echo "$OUT/suragil_${VER}_all.deb"
