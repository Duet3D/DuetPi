ARG BASE_IMAGE=debian:bullseye
FROM ${BASE_IMAGE}

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get -y update && \
    apt-get -y install --no-install-recommends \
        git vim parted python3 python3-license-expression \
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

# cyclonedx-cli has no i386 build, so the i386 container runs the x64 one on the amd64 C and C++ runtimes
ARG CYCLONEDX_VERSION=0.33.1
ENV DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1
RUN case "$(uname -m)" in \
        x86_64) arch=x64 sha256=bfc8b2538da86fe239bc53658bbb63c1c8c510a293c1e6891aa5bea5d3c58746 ;; \
        aarch64) arch=arm64 sha256=b2e9fdf9665ef49868a2ec012171c6e785dcd69745bc5869e53e4f4bfb096a5f ;; \
        *) echo "No cyclonedx-cli build for $(uname -m)" >&2; exit 1 ;; \
    esac && \
    if [ "${arch}" = x64 ] && [ "$(dpkg --print-architecture)" = i386 ]; then \
        apt-get -y update && \
        apt-get -y install --no-install-recommends libc6-amd64 lib64stdc++6 lib64gcc-s1 && \
        rm -rf /var/lib/apt/lists/*; \
    fi && \
    curl -fsSL -o /usr/local/bin/cyclonedx "https://github.com/CycloneDX/cyclonedx-cli/releases/download/v${CYCLONEDX_VERSION}/cyclonedx-linux-${arch}" && \
    echo "${sha256}  /usr/local/bin/cyclonedx" | sha256sum -c && \
    chmod 755 /usr/local/bin/cyclonedx

COPY . /pi-gen/

VOLUME [ "/pi-gen/work", "/pi-gen/deploy"]
