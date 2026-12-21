# fabrikant server image (ADR 0069): the published wheel + git, data in the /data volume.
#
#   docker build -t fabrikant .
#   docker run -p 8321:8321 -v fabrikant-data:/data fabrikant
#   docker exec -it <container> fabrikant user add admin admin --password-stdin   # first login (FABRIKANT_AUTH=local)
#
# Plugins: FROM this image, then `pip install my-fabrikant-steps` (docs/plugins.md).
ARG PYTHON_VERSION=3.12

FROM python:${PYTHON_VERSION}-slim AS build
WORKDIR /src
# Pinned (hadolint DL3013): PyPI keeps every version, so the pin stays installable.
RUN pip install --no-cache-dir build==1.2.2
COPY pyproject.toml README.md ./
COPY src ./src
COPY hatch_build.py ./
COPY scripts ./scripts
RUN python -m build --wheel --outdir /dist

FROM python:${PYTHON_VERSION}-slim
# git: fabrikant drives worktrees/branches by argument list; gh: helper scripts of the bundled loop templates
# (e.g. review-pr); ca-certificates: HTTPS to hosting providers.
# The base tag floats (no digest), so the apt packages pin their version glob `=*` (hadolint DL3008):
# apt resolves each to the candidate of the base's archive at build time — the same version an
# unpinned install would get, but declared (a concrete `=version` would break on the next base update).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git=* gh=* ca-certificates=* \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home fabrikant \
    && mkdir /data && chown fabrikant /data
COPY --from=build /dist/*.whl /tmp/
# Extras of a server on Kubernetes: the Kubernetes sandbox runtime and the PostgreSQL driver (ADR 0075).
# Through a requirements file (hadolint DL3013): the wheel is local, so it pins itself by path.
RUN wheel="$(ls /tmp/*.whl)" \
    && printf 'fabrikant[k8s,postgres] @ file://%s\n' "${wheel}" > /tmp/requirements.txt \
    && pip install --no-cache-dir -r /tmp/requirements.txt \
    && rm /tmp/*.whl /tmp/requirements.txt
# Numeric uid (hadolint DL3066): useradd created exactly this uid, so the passwd entry (home,
# pwd lookups) still resolves; /data is owned by it (FABRIKANT_HOME=/data).
USER 10001:10001
ENV FABRIKANT_HOME=/data \
    FABRIKANT_AUTH=local \
    PYTHONUNBUFFERED=1
VOLUME /data
WORKDIR /data
EXPOSE 8321
# Exec form (hadolint DL3025).
HEALTHCHECK --interval=30s --timeout=5s CMD ["python", "-c", "from urllib.request import urlopen; from fabrikant.config import serve_port; urlopen(f'http://127.0.0.1:{serve_port()}/', timeout=4)"]
ENTRYPOINT ["fabrikant"]
CMD ["serve", "--host", "0.0.0.0"]
