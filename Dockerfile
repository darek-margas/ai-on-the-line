# Pinned by digest so a rebuild of the same commit gives the same image.
# Dependabot proposes the newer digest.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS base

# aotl-level, which levels call recordings, is the one compiled piece. It is
# built on the same base so it runs against the same C library, and only the
# binary is carried over: the final image has no compiler.
FROM base AS leveller
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev && rm -rf /var/lib/apt/lists/*
COPY leveller/aotl-level.c /src/
RUN gcc -std=c11 -O2 -Wall -Wextra -Werror -D_FORTIFY_SOURCE=3 -fstack-protector-strong -fPIE -pie \
        -Wl,-z,relro,-z,now -o /usr/local/bin/aotl-level /src/aotl-level.c -lm \
    && /usr/local/bin/aotl-level --version

FROM base

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 DATA_DIR=/data
WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY phone_agent ./phone_agent
COPY --from=leveller /usr/local/bin/aotl-level /usr/local/bin/aotl-level
# The licence and the attribution term travel with every copy of the image.
COPY LICENSE NOTICE ./

# Run as an ordinary user. /data is where calls and recordings are kept.
RUN useradd --system --uid 10001 --home /app agent && mkdir -p /data && chown agent /data
USER agent

VOLUME /data
EXPOSE 8090 9092
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s     CMD python -c "import socket; socket.create_connection(('127.0.0.1', 8090), 3)"
CMD ["python", "-m", "phone_agent"]
