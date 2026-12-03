FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1
ARG RELEASE_REVISION
LABEL org.opencontainers.image.revision=$RELEASE_REVISION chatshare.service="mirror-control"
WORKDIR /app
COPY requirements.txt /tmp/mirror-requirements.txt
COPY control/requirements.txt /tmp/control-requirements.txt
RUN pip install --require-hashes --no-cache-dir -r /tmp/mirror-requirements.txt -r /tmp/control-requirements.txt
COPY mirror /app/mirror
COPY control/mirror_control /app/mirror_control
COPY control/worker /app/worker
ENV MIRROR_CONTROL_HOST=0.0.0.0
EXPOSE 8910
CMD ["python", "-m", "mirror_control.run"]
