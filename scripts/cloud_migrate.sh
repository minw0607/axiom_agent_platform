#!/usr/bin/env bash
# Run the cloud demo's migrate job and wait for it (ADR 0021). It creates or updates the
# schema and the restricted app role the API and worker connect as. Safe to run again.
# Needs the Azure CLI, signed in to the subscription Terraform uses.
#
#   scripts/cloud_migrate.sh <resource-group> [image]
#
# With an image, the job is moved to it first, so the schema matches the code about to roll
# out. The deploy workflow runs this before it updates the API and worker.
set -euo pipefail

rg="${1:?usage: scripts/cloud_migrate.sh <resource-group> [image]}"
image="${2:-}"
job="migrate"

if [ -n "$image" ]; then
  az containerapp job update --resource-group "$rg" --name "$job" --image "$image" --output none
fi

execution=$(az containerapp job start --resource-group "$rg" --name "$job" --query name --output tsv)
echo "Started ${job} (${execution})"

# The job's own limit is 300 s; allow for the container to be scheduled and pulled.
for _ in $(seq 1 60); do
  status=$(az containerapp job execution show --resource-group "$rg" --name "$job" \
    --job-execution-name "$execution" --query properties.status --output tsv)
  case "$status" in
    Succeeded)
      echo "${job} succeeded"
      exit 0
      ;;
    Failed | Stopped | Degraded)
      echo "${job} ended ${status}; its log is in Log Analytics (ContainerAppConsoleLogs_CL)" >&2
      exit 1
      ;;
  esac
  sleep 10
done
echo "${job} did not finish in 10 minutes" >&2
exit 1
