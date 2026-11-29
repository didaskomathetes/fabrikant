"""Remote run execution, independent of the substrate (ADR 0072).

- :mod:`.delivery`: result delivery port and its local-directory adapter.
- :mod:`.runinput`: what a remote run needs (spec, files, repository), packed on the server.
- :mod:`.publisher` / :mod:`.importer`: both ends of the delivery of a run's results.
- :mod:`.worker`: entry point inside the run pod.
- :mod:`.agentctl`: commands the server runs in the run pod (the server initiates every transfer).
- :mod:`.relay` / ``relay_client.py``: sandboxed commands of a run, executed in a separate pod.
"""
