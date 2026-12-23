"""
cairn-log :: Workflow Pipeline Stages
=====================================

Runnable CLI stages (``alignment``, ``biometrics_log``, ``energy_log``, ``gpx_excel``, ``maps``,
``story_units``, ``synthesize_gpx``, ``tagger``, ``weather_log``), workspace
lifecycle commands (``workspace``), and the annotated GPX exporter
(``annotated_gpx``). Each stage reads shared foundations from ``core/``,
``adapters/``, and ``terrain/`` without sideways imports.
"""
