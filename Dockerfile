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

# GitHub CLI from its official release: Debian's package (2.46) predates `gh api --slurp` (2.48),
# which project helper scripts use. Pinned version + SHA-256 per architecture.
FROM python:${PYTHON_VERSION}-slim AS gh
ARG GH_VERSION=2.108.0
ARG GH_AMD64_SHA256=09e70fd99387e52be0194131aafbac111d3404970ccc0a936f77654bba5f691e
ARG GH_ARM64_SHA256=46bb1b078dc84ce817b6a14dc1eeb3e1d7c7e6c16f61a84b73ed8a2f4466df02
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
# Deliberately unpinned (hadolint DL3008): only this build stage uses curl; the final image keeps
# ca-certificates from its own package list.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && case "$(dpkg --print-architecture)" in \
        amd64) arch=amd64; checksum="${GH_AMD64_SHA256}" ;; \
        arm64) arch=arm64; checksum="${GH_ARM64_SHA256}" ;; \
        *) echo "Unsupported GitHub CLI architecture" >&2; exit 1 ;; \
    esac \
    && curl -fsSL -o /tmp/gh.tar.gz \
        "https://github.com/cli/cli/releases/download/v${GH_VERSION}/gh_${GH_VERSION}_linux_${arch}.tar.gz" \
    && echo "${checksum}  /tmp/gh.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/gh.tar.gz -C /tmp \
    && install -m 0755 "/tmp/gh_${GH_VERSION}_linux_${arch}/bin/gh" /usr/local/bin/gh \
    && rm -rf /tmp/gh.tar.gz "/tmp/gh_${GH_VERSION}_linux_${arch}"

FROM python:${PYTHON_VERSION}-slim
# git: fabrikant drives worktrees/branches by argument list; gh: helper scripts of the bundled loop templates
# (e.g. review-pr); ca-certificates: HTTPS to hosting providers.
# Deliberately unpinned (hadolint DL3008): the base tag floats (no digest), so a concrete `=version`
# would break on the next base update; the packages resolve to the base archive's candidate at build
# time. Dependabot (docker ecosystem) bumps the base image.
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home fabrikant \
    && mkdir /data && chown fabrikant /data
COPY --from=gh /usr/local/bin/gh /usr/local/bin/gh
COPY --from=build /dist/*.whl /tmp/
# Extras of a server on Kubernetes: the Kubernetes sandbox runtime, the PostgreSQL driver and OIDC login
# (ADR 0075, ADR 0046). Deliberately unpinned (hadolint DL3013): the wheel is this repo's own build artifact,
# its PyPI extras float with the latest releases.
# hadolint ignore=DL3013
RUN wheel="$(ls /tmp/*.whl)" && pip install --no-cache-dir "${wheel}[k8s,postgres,oidc]" && rm /tmp/*.whl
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
