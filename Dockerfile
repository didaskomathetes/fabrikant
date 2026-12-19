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
RUN pip install --no-cache-dir build
COPY pyproject.toml README.md ./
COPY src ./src
COPY hatch_build.py ./
COPY scripts ./scripts
RUN python -m build --wheel --outdir /dist

FROM python:${PYTHON_VERSION}-slim
# git: fabrikant drives worktrees/branches by argument list; gh: helper scripts of the bundled loop templates
# (e.g. review-pr); ca-certificates: HTTPS to hosting providers.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git gh ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home fabrikant \
    && mkdir /data && chown fabrikant /data
COPY --from=build /dist/*.whl /tmp/
# Extras of a server on Kubernetes: the Kubernetes sandbox runtime and the PostgreSQL driver (ADR 0075).
RUN wheel="$(ls /tmp/*.whl)" && pip install --no-cache-dir "${wheel}[k8s,postgres]" && rm /tmp/*.whl
USER fabrikant
ENV FABRIKANT_HOME=/data \
    FABRIKANT_AUTH=local \
    PYTHONUNBUFFERED=1
VOLUME /data
WORKDIR /data
EXPOSE 8321
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "from urllib.request import urlopen; from fabrikant.config import serve_port; urlopen(f'http://127.0.0.1:{serve_port()}/', timeout=4)"
ENTRYPOINT ["fabrikant"]
CMD ["serve", "--host", "0.0.0.0"]
