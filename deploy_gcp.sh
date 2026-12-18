#!/usr/bin/env bash
set -euo pipefail

# Script 1-perintah untuk deploy Polymarket Weather + Gemini Analyzer ke Google Cloud Run
# Prasyarat:
#   1. Sudah login gcloud (`gcloud auth login` & `gcloud config set project PROJECT_ID`)
#   2. Sudah set environment variable `GEMINI_API_KEY` sebelum menjalankan script ini:
#      export GEMINI_API_KEY="AIza..."
#      ./deploy_gcp.sh

SERVICE_NAME="${SERVICE_NAME:-polymarket-weather-gemini}"
REGION="${REGION:-asia-southeast2}" # Jakarta (atau ubah ke asia-southeast1 untuk Singapura)

if [[ -z "${GEMINI_API_KEY:-}" ]]; then
  echo "ERROR: Set GEMINI_API_KEY dulu sebelum deploy:"
  echo '  export GEMINI_API_KEY="kunci_gemini_anda"'
  echo "  ./deploy_gcp.sh"
  exit 1
fi

echo "Deploying ${SERVICE_NAME} ke Google Cloud Run (${REGION})..."
gcloud run deploy "${SERVICE_NAME}" \
  --source . \
  --region "${REGION}" \
  --allow-unauthenticated \
  --memory 512Mi \
  --cpu 1 \
  --timeout 120 \
  --set-env-vars "GEMINI_API_KEY=${GEMINI_API_KEY},GEMINI_MODEL=gemini-3-flash-preview,CACHE_TTL_SEC=60"

echo "Deploy selesai! Buka URL Cloud Run yang muncul di atas."
