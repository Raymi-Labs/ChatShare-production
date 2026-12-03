FROM python:3.12-slim
WORKDIR /app
COPY site/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt && useradd --create-home --uid 10001 chatshare && mkdir /state && chown chatshare /state
COPY --chown=chatshare:chatshare site/chatshare_site /app/chatshare_site
USER chatshare
ENV PYTHONUNBUFFERED=1
EXPOSE 8920
CMD ["python", "-m", "chatshare_site"]
