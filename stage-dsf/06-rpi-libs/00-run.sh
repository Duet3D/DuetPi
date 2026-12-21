#!/bin/bash

install -m 644 ./files/*.so "${ROOTFS_DIR}/usr/lib/"
sbom_component rpi-userland-libs "" "Raspberry Pi Ltd" https://github.com/raspberrypi/userland BSD-3-Clause https://github.com/raspberrypi/userland "" $(cd files && printf '/usr/lib/%s\n' *.so)
