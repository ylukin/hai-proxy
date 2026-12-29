# syntax=docker/dockerfile:1

ARG PYTHON_IMAGE=python:3.14-slim-trixie

# --- Build the `hai` command-line client from source ------------------------
FROM ${PYTHON_IMAGE} AS hai-build

ARG HAI_LIB_REPO=https://github.com/ylukin/hai-omni-communication-library.git
ARG HAI_LIB_COMMIT=7f70c2b0b3526951624580895330e2a09f553698

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates gcc git libc6-dev \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /src
RUN git init -q . \
 && git remote add origin "${HAI_LIB_REPO}" \
 && git fetch -q --depth 1 origin "${HAI_LIB_COMMIT}" \
 && git checkout -q FETCH_HEAD

# Built without readline: hai-proxy never uses the interactive mode.
# -fpermissive lets GCC 14 accept the library's pre-C99 code; the rest hardens
# the binary (stack protector, fortify, PIE, full RELRO).
WORKDIR /src/src
RUN mkdir /out \
 && gcc -O2 -w -fcommon -fpermissive \
        -fstack-protector-strong -D_FORTIFY_SOURCE=2 -fPIE -pie -Wl,-z,relro,-z,now \
        -DHAISERIAL_SUPPORT \
        -o /out/hai \
        hai.c help.c readline.c aes.c hai_net.c hai_serial.c omni_protocol.c \
 && /out/hai -h > /dev/null

# --- Runtime ----------------------------------------------------------------
FROM ${PYTHON_IMAGE}

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HAI_CONF=/etc/hai-proxy/hai.conf \
    HAI_PROXY_TOKEN_FILE=/run/secrets/hai_proxy_token

RUN groupadd --system --gid 10001 hai \
 && useradd --system --uid 10001 --gid hai --no-create-home --shell /usr/sbin/nologin hai

WORKDIR /app
COPY requirements.txt .
RUN pip install --require-hashes -r requirements.txt

COPY --from=hai-build /out/hai /usr/local/bin/hai
COPY app.py hai_api.py gunicorn.conf.py ./

USER hai
EXPOSE 7881

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:7881/healthz', timeout=3)"]

CMD ["gunicorn", "--config", "/app/gunicorn.conf.py"]
