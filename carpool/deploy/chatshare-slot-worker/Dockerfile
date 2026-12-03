FROM python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1
ARG RELEASE_REVISION
LABEL org.opencontainers.image.revision=$RELEASE_REVISION \
      chatshare.service="worker" \
      chatshare.binding_protocol="2" chatshare.slot_jobs_protocol="2" \
      chatshare.schema_min="19" chatshare.schema_max="45"
WORKDIR /app
COPY carpool/requirements.txt /tmp/carpool-requirements.txt
COPY mirror-mvp/requirements.txt /tmp/mirror-requirements.txt
RUN pip install --require-hashes --no-cache-dir -r /tmp/carpool-requirements.txt -r /tmp/mirror-requirements.txt
COPY carpool/carpool /app/carpool
COPY mirror-mvp/mirror /app/mirror
COPY carpool/deploy/chatshare-slot-worker/worker.py /app/worker.py
COPY carpool/deploy/chatshare-slot-worker/loop.py /app/loop.py
COPY carpool/deploy/release_probe.py /app/release_probe.py
ENV PYTHON_DOTENV_DISABLED=1 PYTHONDONTWRITEBYTECODE=1
CMD ["python", "/app/loop.py"]
