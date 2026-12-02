"""The factor platform's fafnir side (ADR 0023, ADR 0024, ADR 0026).

``fu`` computes the factor model and hands fafnir files; this package is what
fafnir does with them. :mod:`fafnir.factor.registry` reads the registry file
``fu`` exports and plans what `fafnir factor registry sync` writes. The loader
and the Parquet store arrive with milestone M6
(doc/plans/factor-platform-roadmap.md).
"""
