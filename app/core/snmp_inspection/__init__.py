"""The SNMP inspection: it only ever reads. Import from the modules; nothing is imported here, because
``app.core.snmp_profiles`` needs ``readonly_guard`` and the other modules need ``snmp_profiles``."""

RULE_PREFIX = "snmp_inspection:"  # of events that are only shown on this computer; ``AlertEngine`` leaves them alone
