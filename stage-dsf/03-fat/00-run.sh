#!/bin/bash -e

# Create default RRF directories
mkdir -p "${ROOTFS_DIR}/boot/firmware/filaments"
mkdir -p "${ROOTFS_DIR}/boot/firmware/firmware"
mkdir -p "${ROOTFS_DIR}/boot/firmware/gcodes"
mkdir -p "${ROOTFS_DIR}/boot/firmware/macros"
mkdir -p "${ROOTFS_DIR}/boot/firmware/menu"
mkdir -p "${ROOTFS_DIR}/boot/firmware/sys"
mkdir -p "${ROOTFS_DIR}/boot/firmware/www"

# Install default config.g
install files/config.g "${ROOTFS_DIR}/boot/firmware/sys/config.g"

# Install one-time service to overwrite config.g if it diverges from the shipped default
CONFIG_G_SHA256SUM=$(sha256sum files/config.g | cut -d ' ' -f 1)
install -m 755 files/replace-dsf-configs "${ROOTFS_DIR}/usr/bin/replace-dsf-configs"
sed -i "s/CONFIG_G_SHA256SUM/$CONFIG_G_SHA256SUM/g" "${ROOTFS_DIR}/usr/bin/replace-dsf-configs"
sbom_image_files replace-dsf-configs /usr/bin/replace-dsf-configs

install -m 644 files/replace-dsf-configs.service "${ROOTFS_DIR}/usr/lib/systemd/system/replace-dsf-configs.service"

# Obtain and install the latest RepRapFirmware files for Duet 3
RRF_ASSETS_URL=`curl "https://api.github.com/repos/Duet3D/RepRapFirmware/releases" | jq 'map(select( .prerelease == false )) | .[0].assets_url' -r`
RRF_PKG_URL=`curl "$RRF_ASSETS_URL" | jq '.[] | select(.browser_download_url | test("Duet3Firmware-[0-9].*\\\\.zip$")) | .browser_download_url' -r`
# The release zip is the combined SD bundle, so everything but the DWC web files is firmware
curl -L "$RRF_PKG_URL" | bsdtar -xf - --include "Duet*" -C "${ROOTFS_DIR}/boot/firmware/firmware"
RRF_SBOM_URL=$(curl "$RRF_ASSETS_URL" | jq -r '.[] | select(.name | endswith("-sbom.json")) | .browser_download_url')
sbom_component RepRapFirmware "$(basename "$(dirname "$RRF_PKG_URL")")" "Duet3D Ltd" https://www.duet3d.com "" "" "$RRF_SBOM_URL" /boot/firmware/firmware

# Obtain and install the latest DWC SD package
DWC_ASSETS_URL=`curl "https://api.github.com/repos/Duet3D/DuetWebControl/releases" | jq 'map(select( .prerelease == false )) | .[0].assets_url' -r`
DWC_SD_PKG_URL=`curl "$DWC_ASSETS_URL" | jq '.[] | select(.browser_download_url | test("SD\\\\.zip$")) | .browser_download_url' -r`
curl -L "$DWC_SD_PKG_URL" | bsdtar -xf - -C "${ROOTFS_DIR}/boot/firmware/www"
DWC_SBOM_URL=$(curl "$DWC_ASSETS_URL" | jq -r '.[] | select(.name == "DuetWebControl-sbom.json") | .browser_download_url')
DWC_TAG="$(basename "$(dirname "$DWC_SD_PKG_URL")")"
sbom_component DuetWebControl "${DWC_TAG#v}" "Duet3D Ltd" https://www.duet3d.com "" "" "$DWC_SBOM_URL" /boot/firmware/www

# Enable one-time service
on_chroot << EOF
systemctl daemon-reload
systemctl enable replace-dsf-configs
EOF

