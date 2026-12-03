# 和 mirror-mvp 一样：原样装进容器，不重建不改写。
# 跑在这里的就是本地测过的那份。
FROM python:3.12-slim

ARG RELEASE_REVISION
LABEL org.opencontainers.image.revision=$RELEASE_REVISION \
      chatshare.service="carpool" \
      chatshare.binding_protocol="2" chatshare.slot_jobs_protocol="2" \
      chatshare.schema_min="19" chatshare.schema_max="32"

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY carpool/ ./carpool/

# 0.0.0.0 因为端口要发布到宿主。
ENV CARPOOL_HOST=0.0.0.0 CARPOOL_PORT=8900
EXPOSE 8900
CMD ["python", "-m", "carpool.serve"]
