#!/usr/bin/env bash
# Delete the local cluster and everything in it. Images stay in the local Docker cache.
set -euo pipefail
k3d cluster delete watchstander
