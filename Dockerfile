FROM python:3.12-slim@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b AS base

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY pyproject.toml README.md LICENSE ./
COPY uroboros ./uroboros
COPY .github/constraints.txt /app/constraints.txt
RUN python -m pip install --no-cache-dir -c constraints.txt setuptools \
    && python -m pip install --no-cache-dir --no-build-isolation -c constraints.txt .

FROM base AS compat
COPY scripts/hikka_compat.py /app/scripts/hikka_compat.py
ENTRYPOINT ["python", "-I", "/app/scripts/hikka_compat.py"]

FROM base AS worker
USER 65534:65534
ENTRYPOINT ["python", "-I", "-m", "uroboros.extension_worker"]

FROM base AS runtime
ENV UROBOROS_DATA=/data \
    UROBOROS_DOCKER=1

RUN mkdir -p /data && chown 10001:10001 /data && chmod 0700 /data
VOLUME /data
USER 10001:10001
# First-login web panel: listens on all addresses inside the container; see docker-compose.yml for outside.
EXPOSE 8080
CMD ["python", "-m", "uroboros", "--host", "0.0.0.0"]
