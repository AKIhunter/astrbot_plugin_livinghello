"""One-version dual-write for LivingHello event extras read by LivingEmotion.

LivingEmotion reads these keys across the plugin boundary. Keep writing the
legacy ``_at_guard_*`` names for one release so a rollback to the previous
LivingHello still sees the same delivery state. Delete the legacy writes in
the next release once LivingEmotion only reads ``_livinghello_*``.
"""

LEGACY_PREFIX = "_at_guard_"
NEW_PREFIX = "_livinghello_"
DUAL_WRITE_KEYS = frozenset({
    "_livinghello_delivery_plan",
    "_livinghello_delivery_blocked",
    "_livinghello_superseded",
    "_livinghello_send_check",
})


def set_extra(event, key, value):
    """Write the new key; mirror cross-plugin keys to the legacy name."""
    setter = getattr(event, "set_extra", None)
    if not callable(setter):
        return
    setter(key, value)
    if key in DUAL_WRITE_KEYS:
        setter(LEGACY_PREFIX + key[len(NEW_PREFIX):], value)
