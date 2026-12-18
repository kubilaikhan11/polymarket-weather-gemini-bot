#!/usr/bin/env bash
set -euo pipefail

# Deploy Polymarket Weather 24h + Gemini 4 Carbon Strict 99% WebApp ke Google Cloud Run
# Menggunakan Cloud Secret Manager (tanpa API key plaintext di --set-env-vars)
#
# Prasyarat:
#   1. PROJECT_ID sudah dipilih di gcloud (`gcloud config set project PROJECT_ID`)
#   2. Secret `gemini-api-key` sudah dibuat di Secret Manager dan Service Account Cloud Run
#      sudah diberi role `roles/secretmanager.secretAccessor`.

PROJECT_ID="${PROJECT_ID:-$(gcloud config get project --quiet)}"
SERVICE_NAME="${SERVICE_NAME:-polymarket-weather-gemini}"
REGION="${REGION:-asia-southeast2}"
SECRET_NAME="${SECRET_NAME:-gemini-api-key}"
AUTH_SECRET_NAME="${AUTH_SECRET_NAME:-weather-app-auth}"

if [[ -z "${PROJECT_ID}" ]]; then
  echo "ERROR: Set PROJECT_ID terlebih dahulu (export PROJECT_ID=...)"
  exit 1
fi

echo "Deploying ${SERVICE_NAME} ke Google Cloud Run (project=${PROJECT_ID}, region=${REGION})..."
CLOUDSDK_CORE_INTERACTIVE_UX_STYLE=OFF gcloud run deploy "${SERVICE_NAME}" \
  --project="${PROJECT_ID}" \
  --source . \
  --region="${REGION}" \
  --allow-unauthenticated \
  --memory=512Mi \
  --cpu=1 \
  --timeout=120 \
  --set-secrets="GEMINI_API_KEY=${SECRET_NAME}:latest,APP_AUTH_SECRET_JSON=${AUTH_SECRET_NAME}:latest" \
  --set-env-vars="GEMINI_MODEL=gemini-4-carbon,CACHE_TTL_SEC=60" \
  --labels="managed-by=antigravity" \
  --quiet
