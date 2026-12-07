"""The forecast platform: norn's registry, run loading and the forecast store.

ADR 0037 (the platform), ADR 0038 (storage), ADR 0039 (the artifact contract and
the registry). ``registry`` reads the file ``norn registry export`` writes and plans
``fafnir forecast registry sync``; the loader (``artifact``, ``store``, ``checks``)
arrives with milestone VM-A7.

The package stands apart from :mod:`fafnir.factor`: it may import only helpers the
factor platform's milestone M9 does not change (``fafnir.factor.artifact.sha256_file``
and the JSON Schema validation helper; RV14). Anything else it needs is copied, so
a change to the factor platform cannot move a forecast hash or a forecast refusal.
"""
