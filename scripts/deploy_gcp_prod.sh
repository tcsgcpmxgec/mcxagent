#!/usr/bin/env bash
# ==============================================================================
# End-to-End GCP Production Deployment Script for MCX Crude Quant & Audit Council
# Target GCP Project: mcx01-514711
# Target Region:      asia-south1 (Mumbai)
# Cloud Run Service:  mcxagent-quant-council
# ==============================================================================
set -euo pipefail

PROJECT_ID="${GCP_PROJECT_ID:-mcx01-514711}"
REGION="${GCP_REGION:-asia-south1}"
AR_REPO="${AR_REPO:-mcx-repo}"
SERVICE_NAME="${SERVICE_NAME:-mcxagent-quant-council}"

echo "=================================================================="
echo "1. Configuring active GCP project: ${PROJECT_ID} (${REGION})"
echo "=================================================================="
gcloud config set project "${PROJECT_ID}"

echo "=================================================================="
echo "2. Enabling Required Google Cloud Platform APIs"
echo "=================================================================="
gcloud services enable cloudbuild.googleapis.com \
                       run.googleapis.com \
                       artifactregistry.googleapis.com \
                       secretmanager.googleapis.com \
                       aiplatform.googleapis.com \
                       redis.googleapis.com \
                       --project="${PROJECT_ID}"

echo "=================================================================="
echo "3. Ensuring Artifact Registry Docker Repository (${AR_REPO})"
echo "=================================================================="
gcloud artifacts repositories describe "${AR_REPO}" \
  --location="${REGION}" \
  --project="${PROJECT_ID}" >/dev/null 2>&1 || \
gcloud artifacts repositories create "${AR_REPO}" \
  --repository-format=docker \
  --location="${REGION}" \
  --description="MCX Crude Quant & Audit Council Docker Repository" \
  --project="${PROJECT_ID}"

echo "=================================================================="
echo "4. Applying Least-Privilege IAM Roles for Cloud Build & Runtime"
echo "=================================================================="
PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)')"
COMPUTE_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
CLOUDBUILD_SA="${PROJECT_NUMBER}@cloudbuild.gserviceaccount.com"

for ROLE in \
  "roles/secretmanager.secretAccessor" \
  "roles/aiplatform.user" \
  "roles/datastore.user" \
  "roles/bigquery.dataEditor" \
  "roles/run.admin" \
  "roles/iam.serviceAccountUser" \
  "roles/artifactregistry.writer"; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${COMPUTE_SA}" \
    --role="${ROLE}" \
    --quiet >/dev/null
done

for CB_ROLE in \
  "roles/run.admin" \
  "roles/iam.serviceAccountUser" \
  "roles/artifactregistry.writer"; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${CLOUDBUILD_SA}" \
    --role="${CB_ROLE}" \
    --quiet >/dev/null
done

echo "=================================================================="
echo "5. Submitting Cloud Build Pipeline (cloudbuild.yaml -> Cloud Run)"
echo "=================================================================="
gcloud builds submit \
  --config=cloudbuild.yaml \
  --project="${PROJECT_ID}" \
  --substitutions=_REGION="${REGION}",_SERVICE_NAME="${SERVICE_NAME}",_AR_REPO="${AR_REPO}",_MIN_INSTANCES="1",_MAX_INSTANCES="3",_CONCURRENCY="80"

echo "=================================================================="
echo "6. Verifying Live Cloud Run Service URL & Health Endpoints"
echo "=================================================================="
SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --format='value(status.url)')"
echo "Live Cloud Run URL: ${SERVICE_URL}"
curl -fsSL "${SERVICE_URL}/healthz" | python3 -m json.tool
curl -fsSL "${SERVICE_URL}/api/analytics/live" | python3 -m json.tool
