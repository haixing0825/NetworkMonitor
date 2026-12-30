#!/usr/bin/env bash
# 银河麒麟 V10 (Kylin OS) / Ubuntu / Debian 构建与 .deb 打包脚本（x86_64 与 arm64 飞腾/鲲鹏）
#
# 用法：
#   scripts/build_kylin.sh            # build + package（本机构建，需要 dpkg-deb）
#   scripts/build_kylin.sh build      # 只构建 dist/NetworkMonitor/ 与便携单文件（CI 在 manylinux_2_28 容器内执行）
#   scripts/build_kylin.sh package    # 只把已构建的 dist/ 打成 .deb（CI 在 Ubuntu 宿主机执行）
#
# 发行版要能在老系统上运行，构建机的 glibc 必须不高于目标机：CI 使用
# quay.io/pypa/manylinux_2_28_{x86_64,aarch64} 容器，并用 check_glibc_floor.py 校验产物。
# 容器自带的 /opt/python/cp313-cp313/bin/python 是静态编译（--disable-shared），
# 没有 PyInstaller 必需的 libpython3.13.so，因此只用它安装 uv，再由
# uv python install 取得带共享库的 python-build-standalone 3.13（面向 glibc 2.17 构建）。
# 环境变量：PYTHON（解释器）、SKIP_TESTS=1（跳过单元测试）、VER（版本号）。
# glibc 下限 2.28 为暂定值，拿到麒麟 V10 实机 ldd --version 基线后再调整。
set -euo pipefail

STAGE="${1:-all}"
APP_NAME="network-monitor"
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"
APP_VERSION="4.3.0"
APP_VERSION="${VER:-${APP_VERSION}}"   # CI passes the tag version

select_python() {
    if [ -n "${PYTHON:-}" ]; then
        return
    fi
    local manylinux_python="${MANYLINUX_PYTHON:-/opt/python/cp313-cp313/bin/python}"
    if [ -x "${manylinux_python}" ]; then
        # manylinux_2_28 container: bootstrap uv with the static interpreter,
        # then build with uv's shared-libpython CPython 3.13.
        # Run uv's own binary, never `python -m uv`: that wrapper exports
        # UV_INTERNAL__PARENT_INTERPRETER, and `uv python find --managed-python`
        # then answers with the static parent interpreter (release run 48454554839).
        # --system: never pick up a virtualenv from the working directory either.
        local uv
        "${manylinux_python}" -m pip install --quiet --user "uv>=0.8"
        uv="$("${manylinux_python}" -c 'import os, uv; print(os.fsdecode(uv.find_uv_bin()))')"
        "${uv}" python install 3.13
        PYTHON="$("${uv}" python find --system --managed-python 3.13)"
    else
        PYTHON=python3
    fi
}

require_shared_libpython() {
    local shared
    shared="$("${PYTHON}" -c 'import sysconfig; print(sysconfig.get_config_var("Py_ENABLE_SHARED") or 0)')"
    if [ "${shared}" != "1" ]; then
        echo "错误：${PYTHON} 不带共享库 libpython（未以 --enable-shared 编译），PyInstaller 无法打包。" >&2
        echo "请改用发行版自带的 python3、uv python install 3.13，或用 PYTHON=... 指定其他解释器。" >&2
        exit 1
    fi
}

# 内嵌 SSH 终端（V4.4）所需模块：缺少任何一个，打包仍会“成功”，但终端无法连接。
# 必须与 build.spec 的 terminal_hidden 一致。
TERMINAL_MODULES=(wsproto wsproto.events wsproto.connection h11 uvicorn.protocols.websockets.wsproto_impl)

check_terminal_modules() {
    local module
    for module in "${TERMINAL_MODULES[@]}"; do
        if ! python -c 'import importlib, sys; importlib.import_module(sys.argv[1])' "${module}"; then
            echo "错误：构建环境缺少 ${module}，内嵌 SSH 终端无法使用；请检查 requirements.txt 的安装结果。" >&2
            exit 1
        fi
        if ! grep -qF "\"${module}\"" build.spec; then
            echo "错误：build.spec 的 hiddenimports 未包含 ${module}。" >&2
            exit 1
        fi
    done
}

build() {
    select_python
    require_shared_libpython
    echo "=== 网哨 ${APP_VERSION} 构建（$(uname -m)，${PYTHON}）==="
    if [ ! -f app/web_static/index.html ]; then
        if command -v npm >/dev/null 2>&1; then
            echo "[1/5] 构建前端 (frontend → app/web_static)..."
            (cd frontend && npm ci && npm run build)
        else
            echo "缺少 app/web_static/index.html：请先在有 Node.js 的机器上执行 'cd frontend && npm ci && npm run build'。" >&2
            exit 1
        fi
    else
        echo "[1/5] 使用已构建的前端 app/web_static/"
    fi

    echo "[2/5] 创建隔离构建环境并安装 Python 依赖..."
    if [ ! -d .venv-kylin ]; then
        "${PYTHON}" -m venv .venv-kylin
    fi
    # shellcheck disable=SC1091
    source .venv-kylin/bin/activate
    python -m pip install --upgrade pip
    python -m pip install -r requirements.txt
    check_terminal_modules

    if [ "${SKIP_TESTS:-0}" != "1" ]; then
        echo "[3/5] 运行单元测试..."
        python -B -m unittest discover -s tests
    else
        echo "[3/5] 跳过单元测试 (SKIP_TESTS=1)"
    fi

    echo "[4/5] PyInstaller 打包：安装版 onedir 与便携单文件..."
    python -m PyInstaller --clean --noconfirm build.spec
    python -m PyInstaller --noconfirm build_portable.spec
    chmod +x dist/NetworkMonitor/NetworkMonitor dist/NetworkMonitor-portable

    echo "[5/5] 校验 glibc 下限（最高 GLIBC_2.28）..."
    python scripts/check_glibc_floor.py --max-glibc 2.28 dist/NetworkMonitor
    # 便携单文件：检查引导程序及其内部打包的全部动态库
    python scripts/check_glibc_floor.py --max-glibc 2.28 dist/NetworkMonitor-portable
}

package() {
    if ! command -v dpkg-deb >/dev/null 2>&1; then
        echo "未检测到 dpkg-deb，跳过 .deb 打包；产物在 ${ROOT_DIR}/dist/NetworkMonitor/" >&2
        return 0
    fi
    local arch pkg_dir out_deb
    # New package directories and desktop files must also be accessible under umask 077.
    umask 022
    arch="$(dpkg --print-architecture)"
    pkg_dir="build/deb/${APP_NAME}_${APP_VERSION}_${arch}"
    rm -rf "${pkg_dir}"
    mkdir -p "${pkg_dir}/DEBIAN" "${pkg_dir}/opt/${APP_NAME}" "${pkg_dir}/usr/local/bin" "${pkg_dir}/usr/share/applications"

    cp -a dist/NetworkMonitor/. "${pkg_dir}/opt/${APP_NAME}/"
    chmod 755 "${pkg_dir}/opt/${APP_NAME}/NetworkMonitor"
    if [ -f assets/app_icon.png ]; then
        cp assets/app_icon.png "${pkg_dir}/opt/${APP_NAME}/app_icon.png"
    fi

    cat > "${pkg_dir}/usr/local/bin/${APP_NAME}" <<'EOF'
#!/usr/bin/env bash
exec /opt/network-monitor/NetworkMonitor "$@"
EOF
    chmod 755 "${pkg_dir}/usr/local/bin/${APP_NAME}"

    cat > "${pkg_dir}/usr/share/applications/${APP_NAME}.desktop" <<'EOF'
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

    # Recommends: the local alarm sound plays through paplay or aplay. The window
    # itself needs nothing extra: without a usable WebView it opens in the
    # system browser's --app= window (Kylin ships qaxbrowser / 360).
    cat > "${pkg_dir}/DEBIAN/control" <<EOF
Package: ${APP_NAME}
Version: ${APP_VERSION}
Section: net
Priority: optional
Architecture: ${arch}
Depends: libc6, iputils-ping
Recommends: pulseaudio-utils | alsa-utils
Maintainer: 海星 (Haixing)
Homepage: https://github.com/haixing0825/NetworkMonitor
Description: 网哨 (NetworkMonitor) - 桌面网络监控与运维工作台
 支持 Ping/TCP/HTTP(S)/SNMP 实时监测、深色监控大屏、交换机端口与服务器资源采集。
EOF

    mkdir -p release
    out_deb="release/${APP_NAME}_${APP_VERSION}_${arch}.deb"
    chmod -R go+rX "${pkg_dir}/opt/${APP_NAME}"
    dpkg-deb --root-owner-group --build "${pkg_dir}" "${out_deb}"
    cp dist/NetworkMonitor-portable "release/NetworkMonitor-linux-${arch}"
    echo "=== 打包完成 ==="
    echo "麒麟 .deb 安装包: ${ROOT_DIR}/${out_deb}（安装：sudo dpkg -i ${out_deb}）"
    echo "便携单文件:       ${ROOT_DIR}/release/NetworkMonitor-linux-${arch}"
}

case "${STAGE}" in
    build) build ;;
    package) package ;;
    all) build; package ;;
    *) echo "用法: $0 [build|package|all]" >&2; exit 2 ;;
esac
