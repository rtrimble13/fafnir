"""The business-cycle regime model's fafnir side (ADR 0036; milestone EI-14).

fu estimates the model (its ADR 0012) and hands fafnir a run artifact under the
regime manifest contract (``doc/schemas/regime-manifest.schema.json``).
:mod:`fafnir.regime.artifact` holds the artifact to the contract without the
database; :mod:`fafnir.regime.load` is ``fafnir regime load``: the model's
registration, the input read repeated as of the run's date, the DQ checks and the
promotion into ``core.regime_*`` (migration 0063).

Everything stored here is a filtered probability of a month already observed at the
run's date. Nothing projects it forward (EI-R15).
"""
