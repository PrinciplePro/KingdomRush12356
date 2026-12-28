"""Shared fixtures. Importing any of them arms the write guard for the whole test process."""

from . import write_guard

write_guard.install()
