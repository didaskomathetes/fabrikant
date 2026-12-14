"""Kubernetes adapters (optional extra ``fabrikant[k8s]``).

Stage 1 of ADR 0075 (proposed): the sandbox runtime (``FABRIKANT_SANDBOX_RUNTIME=kubernetes``) runs each
isolated execution in its own pod. Nothing in the core imports this package; the sandbox runtime
registry loads :mod:`fabrikant.k8s.runtime` by name.
"""
