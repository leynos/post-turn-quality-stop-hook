"""The recorded status for a command whose executable never started.

A record names the status a command returned so an operator can tell a build
that failed from one that never ran. A child's own status is either a wait
status in 0-255 or the negative signal number that killed it, so the value here
cannot be mistaken for either. It says "no child answered", which is different
from a child that started and failed.

The value lives in its own module because two layers need it. The process
adapter answers a launch failure with a synthetic result, and the quality
domain records that result's status without importing the adapter. Keeping the
shared vocabulary free of process concerns lets both name the same value
without a domain unit depending on subprocess machinery.
"""

from __future__ import annotations

#: Status recorded for a command that could not be started.
LAUNCH_FAILURE_STATUS = -256
