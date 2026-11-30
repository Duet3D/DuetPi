#!/bin/bash

# The rpd-plym-splash postinst selects the pix theme again on every upgrade, so the Duet
# splash replaces the image of that theme and a diversion keeps the package off the file
on_chroot << EOF
dpkg-divert --local --rename --divert /usr/share/plymouth/pix-splash.png.distrib --add /usr/share/plymouth/themes/pix/splash.png
EOF
install -m644 files/splash.png "${ROOTFS_DIR}/usr/share/plymouth/themes/pix/splash.png"

# Rebuild the initramfs with the new splash and turn off SSH in the GUI variant
on_chroot << EOF
plymouth-set-default-theme -R pix
systemctl disable ssh
EOF
