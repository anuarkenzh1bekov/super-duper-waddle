#!/bin/sh
# Creates the private bucket and one storage user per service with only the rights it needs. Safe to run again.
set -eu
export MC_CONFIG_DIR=/tmp/mc
mc alias set local http://minio:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null
mc mb --ignore-existing local/actionflow
mc anonymous set none local/actionflow

add_user() { # name of the policy, access key, secret key
  mc admin user add local "$2" "$3" >/dev/null
  mc admin policy create local "af-$1" "/init/$1.json" >/dev/null
  # attaching a policy that is already attached is an error for mc; the result is checked instead
  mc admin policy attach local "af-$1" --user "$2" >/dev/null 2>&1 || true
  case "$(mc admin user info local "$2")" in
    *"af-$1"*) ;;
    *) echo "the policy af-$1 is not attached to its user" >&2; exit 1 ;;
  esac
}
add_user api "$API_ACCESS_KEY" "$API_SECRET_KEY"
add_user pipeline "$PIPELINE_ACCESS_KEY" "$PIPELINE_SECRET_KEY"
add_user worker "$WORKER_ACCESS_KEY" "$WORKER_SECRET_KEY"
echo "storage is ready"
