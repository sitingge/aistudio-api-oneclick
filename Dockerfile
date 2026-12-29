# Global build args used in FROM instructions MUST be declared before the first FROM
ARG GO_IMAGE=golang:1.27-bookworm
ARG PYTHON_IMAGE=python:3.11-slim-bookworm

# Stage 1: Build native Go WAA signer daemon (static musl ELF binary)
FROM ${GO_IMAGE} AS signer-builder

ARG ZIG_VERSION=0.17.1
ARG HTTP_PROXY=""
ARG HTTPS_PROXY=""
ARG ALL_PROXY=""
ARG GOPROXY=""

ENV GOTOOLCHAIN=auto \
    HTTP_PROXY=${HTTP_PROXY} \
    HTTPS_PROXY=${HTTPS_PROXY} \
    ALL_PROXY=${ALL_PROXY} \
    GOPROXY=${GOPROXY}

WORKDIR /build
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    xz-utils \
    build-essential \
    file \
    python3 \
    && rm -rf /var/lib/apt/lists/* \
    && ZIG_ARCH="$(uname -m)" \
    && ZIG_TAR="zig-${ZIG_ARCH}-linux-${ZIG_VERSION}.tar.xz" \
    && case "${ZIG_VERSION}-${ZIG_ARCH}" in \
        0.17.1-x86_64) ZIG_SHA256=3581863e3cbcfd0fce0efc682ce7e9e93da96668a977791d356a26d2a7e9b17a ;; \
        0.17.1-aarch64) ZIG_SHA256=a1546d5646eb184437918d6635ca6b762a0e889eac09cef720ee7a1ed3fe7795 ;; \
        *) echo "Unsupported ZIG_VERSION/ZIG_ARCH pin: ${ZIG_VERSION}-${ZIG_ARCH}" >&2; exit 1 ;; \
    esac \
    && ZIG_TMP="$(mktemp -d "${TMPDIR:-/tmp}/zig_dl.XXXXXX")" \
    && (curl -fsSL --retry 2 --connect-timeout 15 --max-time 240 "https://ziglang.org/download/${ZIG_VERSION}/${ZIG_TAR}" -o "${ZIG_TMP}/zig.tar.xz" \
        || curl -fsSL --retry 2 --connect-timeout 15 --max-time 240 "https://ghproxy.net/https://ziglang.org/download/${ZIG_VERSION}/${ZIG_TAR}" -o "${ZIG_TMP}/zig.tar.xz") \
    && echo "${ZIG_SHA256}  ${ZIG_TMP}/zig.tar.xz" | sha256sum -c - \
    && mkdir -p /opt/zig \
    && tar -xJf "${ZIG_TMP}/zig.tar.xz" --strip-components=1 -C /opt/zig \
    && rm -rf "${ZIG_TMP}" \
    && ln -sf /opt/zig/zig /usr/local/bin/zig

COPY waa-signer/ waa-signer/
COPY scripts/updater.py scripts/updater.py
WORKDIR /build/waa-signer
RUN rm -f bin/waa-signer.exe \
    && sed -i 's/\r$//' build.sh \
    && chmod +x build.sh \
    && if [ ! -f "bin/waa-signer" ] || ! file bin/waa-signer | grep -q "ELF"; then \
        ./build.sh; \
    fi \
    && chmod +x bin/waa-signer \
    && ./bin/waa-signer -check \
    && python3 -c "from pathlib import Path; import sys; sys.path.insert(0, '/build/scripts'); import updater; fp = updater.compute_signer_source_fingerprint(Path('/build'), signer_dir=Path('/build/waa-signer')); Path('/build/waa-signer/.signer_source_sha256').write_text((fp or '') + '\n', encoding='utf-8')"

# Stage 2: Runtime Python environment
FROM ${PYTHON_IMAGE}

ARG PIP_INDEX_URL=""

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    AISTUDIO_HOST=0.0.0.0 \
    AISTUDIO_DATA_DIR=/app/data \
    AISTUDIO_ACCOUNTS_DIR=/app/data/accounts \
    AISTUDIO_STATS_FILE=/app/data/stats.json \
    AISTUDIO_ROTATOR_STATE_FILE=/app/data/rotator_state.json \
    AISTUDIO_CONFIG_FILE=/app/data/config.yaml

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    tini \
    gosu \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 aistudio \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/sh aistudio

WORKDIR /app

# Install Python runtime dependencies first for Docker layer caching
COPY requirements.txt pyproject.toml ./
RUN if [ -n "${PIP_INDEX_URL}" ]; then \
        pip install --no-cache-dir -i "${PIP_INDEX_URL}" -r requirements.txt; \
    else \
        pip install --no-cache-dir -r requirements.txt; \
    fi

# Copy ONLY the precompiled static binary and its precomputed source fingerprint (never .deps/)
COPY --from=signer-builder /build/waa-signer/bin/waa-signer /app/waa-signer/bin/waa-signer
COPY --from=signer-builder /build/waa-signer/.signer_source_sha256 /app/waa-signer/.signer_source_sha256

# Copy application code, prebuilt Web UI static assets, extensions, and clean default config template
COPY src/ src/
COPY extension/ extension/
COPY extension-firefox/ extension-firefox/
COPY scripts/updater.py scripts/updater.py
COPY main.py VERSION.txt ./
COPY defaults/config.yaml /app/defaults/config.yaml
COPY docker-entrypoint.sh /app/docker-entrypoint.sh

RUN sed -i 's/\r$//' /app/docker-entrypoint.sh \
    && mkdir -p /app/data/accounts /app/data/waa_workers \
    && chmod +x /app/main.py /app/docker-entrypoint.sh /app/waa-signer/bin/waa-signer \
    && chmod 700 /app/data/accounts \
    && chown -R aistudio:aistudio /app

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=10s --start-period=15s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${AISTUDIO_PORT:-8080}/health" || exit 1

ENTRYPOINT ["/usr/bin/tini", "--", "/app/docker-entrypoint.sh"]
CMD ["python3", "main.py", "server"]
