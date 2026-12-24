#!/bin/bash

POD=$(kubectl get pod \
  -n filesystem-mcp-server \
  -l app=filesystem-mcp \
  -o jsonpath='{.items[0].metadata.name}')

echo "$POD"

tar -C ~/AITestData \
  --no-xattrs \
  --no-mac-metadata \
  -cf - . | \
kubectl exec -i \
  -n filesystem-mcp-server \
  "$POD" -- \
  tar --no-same-owner -xf - -C /data



kubectl exec \
  -n filesystem-mcp-server \
  "$POD" -- \
  ls -lah /data


