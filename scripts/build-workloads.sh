#!/usr/bin/env bash
set -euo pipefail
root="$(cd "$(dirname "$0")/.." && pwd)"
mkdir -p "$root/build/java"
javac -source 8 -target 8 -d "$root/build/java" "$root/workload/java/ComputeWorkload.java"
cd "$root/workload/go"
CGO_ENABLED=0 go build -trimpath -o "$root/build/compute-workload-go" .
cd "$root/workload/key-lookup"
CGO_ENABLED=0 go build -trimpath -o "$root/build/compute-workload-key-lookup" .
