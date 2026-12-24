#!/bin/bash

POD=$(kubectl get pod \
  -n filesystem-mcp-server \
  -l app=filesystem-mcp \
  -o jsonpath='{.items[0].metadata.name}')

kubectl exec \
  -n filesystem-mcp-server \
  "$POD" -- \
  rm -f /data/mcp-test.txt
