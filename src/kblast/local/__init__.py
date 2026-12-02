"""Local BLAST Search: offline searches of the user's own sequences with installed BLAST+.

Isolation rule: nothing in this package imports the NCBI retrieval modules
(``kblast.{ncbi,network,pipeline,service,parsers,sequence,export,preview,lifecycle,storage,
models,config}``), the application module ``kblast.app``, another suite tool (``kannotate``,
``kmatch``, ``kstack``) or a network module (``requests``, ``urllib``, ``http``, ``socket``),
and none of those NCBI modules imports this package. ``kblast.app`` is the only module that
imports both sides; ``tests/kblast/local/test_isolation.py`` enforces the rule in both
directions. The two workspaces share the window and the loopback server, never sequences,
results, stores, locks or metric definitions.
"""
