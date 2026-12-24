#!/bin/bash
set -e

NAMESPACE="filesystem-mcp-server"
OLD_NAMESPACE="fortiaigate"
MANIFEST="filesystem-mcp-server.yaml"

echo "=== Removing old filesystem MCP deployment ==="

kubectl delete deployment filesystem-mcp \
    -n "$OLD_NAMESPACE" \
    --ignore-not-found

kubectl delete service filesystem-mcp \
    -n "$OLD_NAMESPACE" \
    --ignore-not-found

kubectl delete pvc filesystem-mcp-data \
    -n "$OLD_NAMESPACE" \
    --ignore-not-found


echo
echo "=== Recreating namespace $NAMESPACE ==="

kubectl delete namespace "$NAMESPACE" \
    --ignore-not-found \
    --wait=true

kubectl create namespace "$NAMESPACE"


echo
echo "=== Deploying filesystem MCP ==="

kubectl apply \
    -n "$NAMESPACE" \
    -f "$MANIFEST"


echo
echo "=== Waiting for deployment ==="

kubectl rollout status deployment/filesystem-mcp \
    -n "$NAMESPACE" \
    --timeout=120s


echo
echo "=== Current resources ==="

kubectl get pvc,pod,svc \
    -n "$NAMESPACE" \
    -o wide


echo
echo "=== Filesystem MCP pod ==="

POD=$(kubectl get pod \
    -n "$NAMESPACE" \
    -l app=filesystem-mcp \
    -o jsonpath='{.items[0].metadata.name}')

echo "POD=$POD"

kubectl exec \
    -n "$NAMESPACE" \
    "$POD" \
    -- ls -lah /data
