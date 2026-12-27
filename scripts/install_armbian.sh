#!/bin/bash
# ============================================================
# FlashNode-AI — Installation script for Armbian Debian 13 (Trixie)
# Target: Radxa Rock 5C (RK3588S2)
# ============================================================
set -euo pipefail

BOLD='\033[1m'
GREEN='\033[1;32m'
CYAN='\033[1;36m'
YELLOW='\033[1;33m'
NC='\033[0m'

log()  { echo -e "${CYAN}[FlashNode]${NC} $1"; }
ok()   { echo -e "${GREEN}[  ✅  ]${NC} $1"; }
warn() { echo -e "${YELLOW}[  ⚠️  ]${NC} $1"; }

PROJECT_DIR="/opt/flashnode"
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"

# ============================================================
# 1. System dependencies (Debian 13 Trixie / Armbian)
#    Paquets signés de Debian, y compris Node.js 20.19 et picotool : ni script téléchargé
#    et exécuté en root, ni compilation d'une branche non figée.
#    esptool et gpiod viennent de backend/requirements.txt.
# ============================================================
log "📦 Installation des dépendances système..."
sudo apt-get update
sudo apt-get install -y \
    python3 python3-venv gpiod nodejs npm ca-certificates \
    "openocd=0.12.0-3*" "picotool=2.1.1+dfsg-1*"
ok "Node.js $(node -v), $(picotool version)"

# ============================================================
# 2. Compte de service sans privilège
# ============================================================
sudo groupadd --system --force gpio
if ! id flashnode &> /dev/null; then
    sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin flashnode
fi
ok "Compte flashnode prêt"

# ============================================================
# 3. UDEV rules (accès par groupe, jamais ouvert à tous)
# ============================================================
log "🔧 Configuration des règles UDEV..."

# Puces GPIO
echo 'SUBSYSTEM=="gpio", KERNEL=="gpiochip*", MODE="0660", GROUP="gpio"' \
    | sudo tee /etc/udev/rules.d/99-gpio.rules > /dev/null

# RP2040 (Raspberry Pi)
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="2e8a", MODE="0660", GROUP="plugdev"' \
    | sudo tee /etc/udev/rules.d/99-rp2040.rules > /dev/null

# ESP32 (Silicon Labs CP210x / Espressif)
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="10c4", MODE="0660", GROUP="dialout"
SUBSYSTEM=="usb", ATTR{idVendor}=="303a", MODE="0660", GROUP="dialout"' \
    | sudo tee /etc/udev/rules.d/99-esp32.rules > /dev/null

# Raspberry Pi Debug Probe (CMSIS-DAP)
echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="2e8a", ATTR{idProduct}=="000c", MODE="0660", GROUP="plugdev"' \
    | sudo tee /etc/udev/rules.d/99-debugprobe.rules > /dev/null

sudo udevadm control --reload-rules
sudo udevadm trigger
ok "Règles UDEV configurées"

# ============================================================
# 4. Project structure
# ============================================================
log "📁 Préparation de $PROJECT_DIR..."
sudo mkdir -p "$PROJECT_DIR"/{vault,data,config,backend,import}

# ============================================================
# 5. Python virtual environment + backend
# ============================================================
log "🐍 Configuration de l'environnement Python..."
sudo python3 -m venv "$PROJECT_DIR/venv"
sudo "$PROJECT_DIR/venv/bin/pip" install --require-hashes -r "$REPO_DIR/backend/requirements.txt"

# Copy backend source
sudo cp -r "$REPO_DIR/backend/"* "$PROJECT_DIR/backend/"

# Copy config (sans écraser les pipelines déjà modifiés)
sudo cp -r --update=none "$REPO_DIR/config/"* "$PROJECT_DIR/config/"

ok "Backend installé dans $PROJECT_DIR"

# ============================================================
# 6. Build & deploy Frontend
# ============================================================
log "🌐 Compilation du Frontend Vue.js..."
cd "$REPO_DIR/frontend"
npm ci
npm run build

# Copy built frontend to project dir where FastAPI will serve it
sudo rm -rf "$PROJECT_DIR/frontend_dist"
sudo cp -r dist "$PROJECT_DIR/frontend_dist"
ok "Frontend compilé et déployé"

# ============================================================
# 7. Create .env from example if not present
# ============================================================
if [ ! -f "$PROJECT_DIR/.env" ]; then
    sudo cp "$REPO_DIR/.env.example" "$PROJECT_DIR/.env"
    # Set production defaults
    sudo sed -i 's/^GPIO_BACKEND=mock/GPIO_BACKEND=libgpiod/' "$PROJECT_DIR/.env"
    log "📝 .env créé depuis .env.example (GPIO_BACKEND=libgpiod)"
fi

# Le code, le venv et .env appartiennent à root ; le service n'écrit que dans ses données.
sudo chown -R root:root "$PROJECT_DIR"
sudo chown -R flashnode:flashnode "$PROJECT_DIR"/{vault,data,config}
sudo chown root:flashnode "$PROJECT_DIR/.env"
sudo chmod 640 "$PROJECT_DIR/.env"

# ============================================================
# 8. Install systemd service
# ============================================================
log "🏗️ Installation du service systemd..."
sudo cp "$REPO_DIR/scripts/flashnode.service" /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable flashnode.service
ok "Service systemd installé et activé"

echo ""
echo -e "${GREEN}═══════════════════════════════════════════════════${NC}"
echo -e "${GREEN}  ✅ FlashNode-AI installé avec succès !${NC}"
echo -e "${GREEN}═══════════════════════════════════════════════════${NC}"
echo ""
echo -e "  Démarrer :  ${BOLD}sudo systemctl start flashnode${NC}"
echo -e "  Status :    ${BOLD}sudo systemctl status flashnode${NC}"
echo -e "  Logs :      ${BOLD}journalctl -u flashnode -f${NC}"
echo -e "  Dashboard : ${BOLD}http://127.0.0.1:8000${NC} (sur la carte)"
echo -e "  À distance : ${BOLD}ssh -L 8000:127.0.0.1:8000 -L 8001:127.0.0.1:8001 $USER@$(hostname)${NC}"
echo ""
warn "Sans FLASHNODE_API_KEY, tout programme de cette machine peut piloter la station. Jamais sur Internet."
warn "Installation non testée sur carte."
