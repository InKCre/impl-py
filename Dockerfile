ARG PYTHON_VERSION=3.12
ARG SOURCE_REVISION=unknown

FROM python:${PYTHON_VERSION}-slim AS builder

ARG PDM_VERSION=2.28.0
ENV PDM_CHECK_UPDATE=false \
    PDM_IGNORE_SAVED_PYTHON=1 \
    PDM_VENV_IN_PROJECT=1
WORKDIR /app

# Keep the installer on the httpx API used by PDM 2.28.
RUN pip install --no-cache-dir "pdm==${PDM_VERSION}" "unearth==0.18.3" "hishel==1.3.0" \
    && python -c "from pdm.models.session import PDMPyPIClient"

COPY pyproject.toml pdm.lock ./
RUN --mount=type=cache,target=/root/.cache/pdm,sharing=locked \
    pdm install -G app --prod --no-editable --frozen-lockfile --no-self
# Resolve the build backend before copying sources. Only the wheel goes into the app venv.
RUN python -c 'import tomllib; print(*tomllib.load(open("pyproject.toml", "rb"))["build-system"]["requires"], sep="\n")' > /tmp/build.txt \
    && pip install --no-cache-dir -r /tmp/build.txt
COPY README.md LICENSE ./
COPY inkcre_core/ inkcre_core/
RUN --network=none pip wheel --no-deps --no-build-isolation --wheel-dir /tmp/dist . \
    && .venv/bin/python -m pip install --no-deps --no-index /tmp/dist/*.whl \
    && test -x /app/.venv/bin/monty


FROM python:${PYTHON_VERSION}-slim AS runtime

ENV INKCRE_ENV_FILE="" \
    MONTY_BIN="/app/.venv/bin/monty" \
    PATH="/app/.venv/bin:${PATH}" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
WORKDIR /app

RUN apt-get update \
    && apt-get install --yes --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 inkcre \
    && useradd --uid 10001 --gid inkcre --create-home inkcre

COPY --from=builder --chown=inkcre:inkcre /app/.venv /app/.venv
COPY --chown=inkcre:inkcre app/ app/
COPY --chown=inkcre:inkcre libs/ libs/
COPY --chown=inkcre:inkcre migrations/ migrations/
COPY --chown=inkcre:inkcre scripts/ scripts/
COPY --chown=inkcre:inkcre utils/ utils/
COPY --chown=inkcre:inkcre \
    alembic.ini \
    pdm.lock \
    pyproject.toml \
    run.py \
    ./

ARG SOURCE_REVISION
LABEL org.opencontainers.image.revision="${SOURCE_REVISION}"
ENV INKCRE_SOURCE_REVISION="${SOURCE_REVISION}"

USER inkcre

EXPOSE 8000
ENTRYPOINT []
CMD ["python", "scripts/container.py", "web"]


FROM runtime AS service

LABEL io.inkcre.database-schema.manifest="/app/database-contract/manifest.json" \
    io.inkcre.database-schema.path="/app/database-contract/database-schema.sql"
COPY --chown=inkcre:inkcre release/database-contract/ database-contract/


FROM service AS heroku-release

CMD ["python", "-c", "print('database lifecycle completed before Heroku release')"]


FROM service AS heroku-web


FROM service AS artifact
