"""Economic indicators: the registry's file, its catalogue and its sync (ADR 0031).

``doc/indicators/inventory.toml`` is the desired state of the indicator registry.
:mod:`fafnir.indicators.inventory` reads and checks it, :mod:`.catalogue` renders
``doc/indicators/catalogue.md`` from it, and :mod:`.registry` plans what
``fafnir indicators sync`` writes to ``core.indicator_series`` and the records
beside it (migration 0056). The loader, the reads and the checks are later
milestones (EI-3 to EI-5).

This package imports nothing outside the standard library at module level, so the
docs gate can run ``python3 -m fafnir.indicators.catalogue --check`` from a bare
checkout.
"""
