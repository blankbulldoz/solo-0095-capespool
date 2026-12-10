FROM python:3.12-slim-bookworm
WORKDIR /srv
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY cape cape
COPY drill drill
COPY ops ops
COPY web web
RUN python -m compileall -q cape drill ops
CMD ["python", "-m", "cape.gateway"]
