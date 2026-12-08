# One image for collector and api. Stage 1 builds the UI; stage 2 is Python.
FROM node:22-alpine AS ui
WORKDIR /ui
COPY ui/ ./
RUN if [ -f package.json ]; then npm ci && npm run build; else mkdir -p dist; fi

FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 MIGRATIONS_DIR=/srv/db/migrations UI_DIST_DIR=/srv/ui/dist
WORKDIR /srv
COPY backend/pyproject.toml backend/pyproject.toml
COPY backend/app backend/app
RUN pip install ./backend
COPY db/migrations db/migrations
COPY --from=ui /ui/dist ui/dist
WORKDIR /srv/backend
USER nobody
CMD ["python", "-m", "app.collector.main"]
