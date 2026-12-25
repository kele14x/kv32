FROM ubuntu:24.04

ARG TARGETARCH
RUN test "$TARGETARCH" = amd64 \
    || { printf 'The upstream prebuilt toolchain requires --platform linux/amd64.\n' >&2; exit 1; }

RUN apt-get update --error-on=any \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        build-essential ca-certificates curl file git \
        libffi-dev libgmp-dev libmpc3 libmpfr6 libssl-dev libyaml-dev \
        pkg-config python3 python3-venv ruby ruby-dev verilator xz-utils zlib1g-dev \
    && rm -rf /var/lib/apt/lists/*

ARG GNU_TOOLCHAIN_RELEASE=2026.12.25
ARG GNU_TOOLCHAIN_SHA256=1b02f7369ff979be1767b0a6a91aaef7e914384981acac123ca603e2d403d081
RUN set -eu; \
    mkdir -p /tmp/gnu-download /opt/riscv; \
    curl --fail --location --connect-timeout 15 --max-time 600 \
        "https://github.com/riscv-collab/riscv-gnu-toolchain/releases/download/${GNU_TOOLCHAIN_RELEASE}/riscv32-elf-ubuntu-24.04-gcc.tar.xz" \
        --output /tmp/gnu-download/gnu.tar.xz; \
    printf '%s  %s\n' "$GNU_TOOLCHAIN_SHA256" /tmp/gnu-download/gnu.tar.xz | sha256sum --check -; \
    tar -xJf /tmp/gnu-download/gnu.tar.xz -C /opt/riscv --strip-components=1; \
    rm -rf /tmp/gnu-download

ARG UV_VERSION=0.13.10
RUN set -eu; \
    mkdir -p /tmp/sail-download /opt/sail; \
    curl --fail --location --connect-timeout 15 --max-time 120 \
        "https://github.com/riscv/sail-riscv/releases/download/0.16/sail-riscv-Linux-x86_64.tar.gz" \
        --output /tmp/sail-download/sail.tar.gz; \
    printf '%s  %s\n' f9bb8a32b8f3eddbdf69b3a29d96dff4ba1e77f45877165e0478418367da6bee /tmp/sail-download/sail.tar.gz | sha256sum --check -; \
    tar -xzf /tmp/sail-download/sail.tar.gz -C /opt/sail --strip-components=1; \
    rm -rf /tmp/sail-download

ENV PATH="/opt/riscv/bin:/opt/act4/.venv/bin:/opt/sail/bin:${PATH}" \
    VIRTUAL_ENV=/opt/act4/.venv \
    CROSS_COMPILE=riscv32-unknown-elf- \
    CXX=g++ \
    XDG_CACHE_HOME=/opt/udb-cache \
    BUNDLE_FROZEN=true

COPY deps/riscv-arch-test/pyproject.toml deps/riscv-arch-test/uv.lock deps/riscv-arch-test/README.md /opt/act4/
COPY deps/riscv-arch-test/framework /opt/act4/framework
COPY deps/riscv-arch-test/generators /opt/act4/generators
RUN python3 -m venv /opt/uv \
    && /opt/uv/bin/pip install --no-cache-dir "uv==${UV_VERSION}" \
    && /opt/uv/bin/uv sync --project /opt/act4 --frozen --no-dev --python /usr/bin/python3 \
    && gem install bundler -v 4.1.1 --no-document \
    && BUNDLE_GEMFILE=/opt/act4/framework/src/act/data/Gemfile bundle install --jobs 4

RUN test "$(riscv32-unknown-elf-gcc -dumpmachine)" = riscv32-unknown-elf \
    && test "$(riscv32-unknown-elf-gcc -dumpversion | cut -d . -f 1)" -ge 15 \
    && riscv32-unknown-elf-gcc --version \
    && riscv32-unknown-elf-ld --version \
    && riscv32-unknown-elf-objdump --version \
    && g++ --version \
    && test "$(sail_riscv_sim --version)" = 0.16 \
    && verilator --version \
    && act --help > /dev/null \
    && printf '.globl _start\n_start: addi a0, zero, 1\n' > /tmp/rv32-smoke.S \
    && riscv32-unknown-elf-gcc -march=rv32ia_zicsr -mabi=ilp32 -nostdlib -static \
        -Wl,--no-relax /tmp/rv32-smoke.S -o /tmp/rv32-smoke.elf \
    && riscv32-unknown-elf-readelf -h /tmp/rv32-smoke.elf \
    && rm /tmp/rv32-smoke.S /tmp/rv32-smoke.elf

WORKDIR /work/kv32
CMD ["bash"]
