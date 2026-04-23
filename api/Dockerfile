#   Base stage — shared by dev and production. Production uses this
#   directly (final target = base); dev extends it to bake in the
#   dev-mode marker file required by api/dev_mode.py. The marker is
#   intentionally *not* in the base stage: that's the whole point of
#   the three-signal gate — a production image that somehow gets
#   SKIP_AUTH=true at runtime still fails the check because the
#   filesystem marker is absent.
FROM python:3.12-slim AS base

WORKDIR /workspace

# Install dependencies
COPY api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy API code
COPY api/ ./api/

EXPOSE 8000

CMD ["uvicorn", "api.app:app", "--host", "0.0.0.0", "--port", "8000"]


#   Dev stage — identical to base plus the dev-mode marker. Opt in by
#   building with `--target dev` (docker-compose.yml sets this). Never
#   use this stage for production deployments.
FROM base AS dev

# Mark this image as eligible for dev-mode auth bypass. api/dev_mode.py
# checks for this file alongside SKIP_AUTH=true AND ALLOW_UNSAFE_DEV_MODE=1
# before enabling mock auth. The presence of this file alone is not
# enough — all three signals must coincide and the process must not be
# running on ECS/Fargate.
RUN touch /workspace/.dev-mode-allowed

CMD ["uvicorn", "api.app:app", "--host", "0.0.0.0", "--port", "8000"]
