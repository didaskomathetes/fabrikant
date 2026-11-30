"""Kubernetes substrate for runs (ADR 0073): one Job per run, sandboxed commands in separate pods.

Selected with ``FABRIKANT_LAUNCHER=k8s`` and configured by the file named in ``FABRIKANT_K8S_CONFIG``.
The official client is an optional extra (``fabrikant[k8s]``) and imported only by
:mod:`fabrikant.k8s.cluster`.
"""
