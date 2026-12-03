# As-is, in a container: the same `python -m mirror.serve`, nothing rebuilt or
# rewritten. The image is built from this directory, so what runs on the server is
# what was tested locally.
FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1

ARG RELEASE_REVISION
LABEL org.opencontainers.image.revision=$RELEASE_REVISION \
      chatshare.service="mirror" \
      chatshare.binding_protocol="2" chatshare.slot_jobs_protocol="2" \
      chatshare.schema_min="19" chatshare.schema_max="34"

WORKDIR /app
COPY requirements.txt ./
RUN pip install --require-hashes --no-cache-dir -r requirements.txt && \
    groupadd -g 10001 chatshare && \
    useradd -u 10001 -g 10001 -s /sbin/nologin -M chatshare
COPY mirror/ ./mirror/

# 0.0.0.0 because the port is published to the host.
ENV MIRROR_HOST=0.0.0.0 MIRROR_PORT=8899
EXPOSE 8899
USER chatshare
CMD ["python", "-m", "mirror.serve"]
