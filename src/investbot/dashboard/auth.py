"""Password check for the dashboard.

The password comes from DASHBOARD_PASSWORD. Without it the dashboard refuses
to show anything (fail closed). Comparison is constant-time and every failed
attempt costs a delay, which slows down guessing.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time

ENV_VAR = "DASHBOARD_PASSWORD"
MIN_LENGTH = 12
FAIL_DELAY_S = 1.5


def configured_password() -> str | None:
    pw = os.environ.get(ENV_VAR)
    return pw if pw else None


def password_problem(pw: str | None) -> str | None:
    if pw is None:
        return f"{ENV_VAR} no està definida: el tauler no es mostra sense contrasenya."
    if len(pw) < MIN_LENGTH:
        return f"{ENV_VAR} és massa curta (mínim {MIN_LENGTH} caràcters)."
    return None


def check(candidate: str, expected: str, sleep=time.sleep) -> bool:
    # Hash both so compare_digest gets equal-length inputs.
    a = hashlib.sha256(candidate.encode("utf-8")).digest()
    b = hashlib.sha256(expected.encode("utf-8")).digest()
    ok = hmac.compare_digest(a, b)
    if not ok:
        sleep(FAIL_DELAY_S)
    return ok
