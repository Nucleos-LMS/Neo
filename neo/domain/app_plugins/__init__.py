"""Capability modules: the provider-specific half of a unified mechanism.

One subpackage per app that SHIPS a record (``neo/domain/app_records/
<slug>.json``) and needs behaviour no record field can express — how bytes
are put on its wire, how a card looks there, how its ids read to a person.
Resolved by ``neo.core.app_plugins.plugin(slug)``, which derives the module
from the slug and the shipped record; a runtime-created record never reaches
code here.
"""
