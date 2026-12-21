ARG BASE_IMAGE=debian:bullseye
FROM ${BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get -y update && \
    apt-get -y install --no-install-recommends \
        git vim parted \
        quilt coreutils qemu-user debootstrap zerofree zip dosfstools e2fsprogs\
        libarchive-tools libcap2-bin rsync grep udev xz-utils curl xxd file kmod bc \
        ca-certificates fdisk gpg gpgv pigz arch-test jq \
    && rm -rf /var/lib/apt/lists/*

# uname reports the host kernel, which runs the static syft binary even in the i386 container
ARG SYFT_VERSION=1.58.0
RUN case "$(uname -m)" in \
        x86_64) arch=amd64 ;; \
        aarch64) arch=arm64 ;; \
        *) echo "No syft build for $(uname -m)" >&2; exit 1 ;; \
    esac && \
    tarball="syft_${SYFT_VERSION}_linux_${arch}.tar.gz" && \
    cd /tmp && \
    curl -fsSLO "https://github.com/anchore/syft/releases/download/v${SYFT_VERSION}/${tarball}" && \
    curl -fsSL "https://github.com/anchore/syft/releases/download/v${SYFT_VERSION}/syft_${SYFT_VERSION}_checksums.txt" | grep " ${tarball}\$" | sha256sum -c && \
    tar -xzf "${tarball}" -C /usr/local/bin syft && \
    rm "${tarball}"

COPY . /pi-gen/

VOLUME [ "/pi-gen/work", "/pi-gen/deploy"]
