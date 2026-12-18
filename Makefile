# Makefile for the local Kind cluster used by the k8s-tests harness.
#
# The cluster itself is managed by the harness CLI (`k8s-tests cluster` /
# `k8s-tests down`), run through `uv` so the pinned dependencies from uv.lock
# are used. See README.md ("Local Kind harness") for the full flow.

UV ?= uv
K8S_TESTS := $(UV) run k8s-tests

.DEFAULT_GOAL := help

.PHONY: help cluster-up cluster-down cluster-status up down

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

cluster-up: ## Start the Kind cluster (idempotent) and wait for its nodes
	$(K8S_TESTS) cluster

cluster-down: ## Tear down the Kind cluster
	$(K8S_TESTS) down

cluster-status: ## Show the cluster status (operators, pods, operands)
	$(K8S_TESTS) status

up: ## Start the cluster and deploy the full operator stack (needs OPERATOR_REPO)
	$(K8S_TESTS) up

down: cluster-down ## Alias for cluster-down
