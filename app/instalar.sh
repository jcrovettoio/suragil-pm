#!/usr/bin/env bash
# Instala SurAgil.pm como servicio de tu usuario: arranca solo al encender el equipo.
# Uso:  bash instalar.sh
set -e
DIR="$(cd "$(dirname "$0")" && pwd)"
command -v python3 >/dev/null || { echo "Falta python3: sudo apt install python3"; exit 1; }
[ -f "$DIR/config.json" ] || cp "$DIR/config.example.json" "$DIR/config.json"
systemctl --user disable --now rumbo.service 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/rumbo.service"
mkdir -p "$HOME/.config/systemd/user"
cat > "$HOME/.config/systemd/user/suragil.service" <<EOF
[Unit]
Description=SurAgil.pm - gestion de proyectos LBPLCM
After=network.target

[Service]
WorkingDirectory=$DIR
ExecStart=/usr/bin/python3 $DIR/server.py
Restart=on-failure

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now suragil.service
loginctl enable-linger "$USER" 2>/dev/null || sudo loginctl enable-linger "$USER" || true
echo
echo "Listo. Abre http://localhost:8080 en este equipo."
echo "Para otros equipos de la red usa http://$(hostname -I | awk '{print $1}'):8080"
echo "Si no abre desde otros equipos:  sudo ufw allow 8080/tcp"
echo "Estado:  systemctl --user status suragil     Registros:  journalctl --user -u suragil -f"
