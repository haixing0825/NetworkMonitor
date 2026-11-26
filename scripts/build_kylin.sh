#!/usr/bin/env bash
# 银河麒麟 V10 (Kylin OS) / Ubuntu / Debian 一键构建与 .deb 打包脚本
# 支持 x86_64 与 arm64 (飞腾 / 鲲鹏) 架构
set -euo pipefail

APP_NAME="network-monitor"
APP_VERSION="3.0.0"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ARCH="$(dpkg --print-architecture 2>/dev/null || uname -m)"

echo "=== 网哨 (NetworkMonitor) 麒麟/Linux 构建脚本 ==="
echo "项目目录: ${ROOT_DIR}"
echo "当前架构: ${ARCH}"

cd "${ROOT_DIR}"

echo "[1/5] 检查系统依赖 (python3-tk / 中文字体 / 托盘支持)..."
if command -v apt-get >/dev/null 2>&1; then
    echo "提示：如缺少依赖，可先执行："
    echo "  sudo apt-get update && sudo apt-get install -y python3-tk python3-venv fonts-noto-cjk iputils-ping"
fi

echo "[2/5] 创建隔离构建环境并安装 Python 依赖..."
if [ ! -d ".venv-kylin" ]; then
    python3 -m venv .venv-kylin
fi
# shellcheck disable=SC1091
source .venv-kylin/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt

echo "[3/5] 运行单元测试验证..."
python -B -m unittest discover -s tests -v

echo "[4/5] 使用 PyInstaller 构建单文件二进制..."
python -m PyInstaller --clean --noconfirm build.spec
chmod +x dist/NetworkMonitor

echo "[5/5] 生成麒麟/Debian .deb 安装包..."
if command -v dpkg-deb >/dev/null 2>&1; then
    PKG_DIR="build/deb/${APP_NAME}_${APP_VERSION}_${ARCH}"
    rm -rf "${PKG_DIR}"
    mkdir -p "${PKG_DIR}/DEBIAN"
    mkdir -p "${PKG_DIR}/opt/${APP_NAME}"
    mkdir -p "${PKG_DIR}/usr/local/bin"
    mkdir -p "${PKG_DIR}/usr/share/applications"

    cp dist/NetworkMonitor "${PKG_DIR}/opt/${APP_NAME}/NetworkMonitor"
    chmod 755 "${PKG_DIR}/opt/${APP_NAME}/NetworkMonitor"
    if [ -f "assets/app_icon.png" ]; then
        cp assets/app_icon.png "${PKG_DIR}/opt/${APP_NAME}/app_icon.png"
    fi

    cat > "${PKG_DIR}/usr/local/bin/${APP_NAME}" <<'EOF'
#!/usr/bin/env bash
exec /opt/network-monitor/NetworkMonitor "$@"
EOF
    chmod 755 "${PKG_DIR}/usr/local/bin/${APP_NAME}"

    cat > "${PKG_DIR}/usr/share/applications/${APP_NAME}.desktop" <<'EOF'
[Desktop Entry]
Type=Application
Version=1.0
Name=网哨 (NetworkMonitor)
Comment=本地网络监控与运维工作台
Exec=/opt/network-monitor/NetworkMonitor
Icon=/opt/network-monitor/app_icon.png
Path=/opt/network-monitor
Terminal=false
Categories=Network;Monitor;System;
EOF

    cat > "${PKG_DIR}/DEBIAN/control" <<EOF
Package: ${APP_NAME}
Version: ${APP_VERSION}
Section: net
Priority: optional
Architecture: ${ARCH}
Depends: libc6, iputils-ping
Maintainer: 海星 (Haixing)
Homepage: https://github.com/mhx2604696547/NetworkMonitor
Description: 网哨 (NetworkMonitor) - 桌面网络监控与运维工作台
 支持 Ping/TCP/HTTP(S)/SNMP 实时监测、深色监控大屏、交换机端口与服务器资源采集。
EOF

    mkdir -p release
    OUT_DEB="release/${APP_NAME}_${APP_VERSION}_${ARCH}.deb"
    dpkg-deb --build "${PKG_DIR}" "${OUT_DEB}"
    echo "=== 构建完成 ==="
    echo "独立可执行文件: ${ROOT_DIR}/dist/NetworkMonitor"
    echo "麒麟 .deb 安装包: ${ROOT_DIR}/${OUT_DEB}"
    echo "安装命令: sudo dpkg -i ${OUT_DEB}"
else
    echo "未检测到 dpkg-deb，已完成独立可执行文件构建：${ROOT_DIR}/dist/NetworkMonitor"
fi
