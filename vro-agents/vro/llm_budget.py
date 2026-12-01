"""Spend limits kept in the database, so they hold across replicas, workers and restarts.

Before a billable call an upper estimate is RESERVED with a single conditional update; afterwards the reservation is replaced by the actual
cost. Spent plus reserved can therefore never pass a limit because of concurrency. A process that dies mid-call leaves its reservation in
place, which errs on the side of spending less.
"""
from __future__ import annotations

from .util import iso, now

ALERT_AT = 0.8
_EPS = 1e-9


class BudgetExceededError(Exception):
    pass


class BudgetLedger:
    def __init__(self, store):
        self.store = store

    def row(self, scope: str) -> dict | None:
        return self.store.one("SELECT * FROM llm_budgets WHERE scope_key=?", (scope,))

    def _ensure(self, scope: str, tenant: str, limit: float) -> None:
        self.store.execute("INSERT INTO llm_budgets(scope_key,tenant_id,limit_usd,spent_usd,reserved_usd,alerted,updated_at) VALUES(?,?,?,0,0,0,?) "
                           "ON CONFLICT DO NOTHING", (scope, tenant, limit, iso(now())))

    def check(self, scopes: list[tuple[str, float]]) -> None:
        for scope, limit in scopes:
            r = self.row(scope)
            if r and r["spent_usd"] + r["reserved_usd"] >= limit - _EPS and limit > 0:
                raise BudgetExceededError(f"budget {scope} ${limit:.2f} exhausted (spent ${r['spent_usd']:.4f}, reserved ${r['reserved_usd']:.4f})")

    def reserve(self, tenant: str, scopes: list[tuple[str, float]], amount: float) -> None:
        """All scopes or none."""
        with self.store.tx():
            for scope, limit in scopes:
                self._ensure(scope, tenant, limit)
                if not self.store.execute("UPDATE llm_budgets SET reserved_usd=reserved_usd+?, limit_usd=?, updated_at=? "
                                          "WHERE scope_key=? AND spent_usd+reserved_usd+?<=?", (amount, limit, iso(now()), scope, amount, limit + _EPS)):
                    r = self.row(scope)
                    raise BudgetExceededError(f"budget {scope} ${limit:.2f} cannot cover this call (spent ${r['spent_usd']:.4f}, "
                                              f"reserved ${r['reserved_usd']:.4f}, needs up to ${amount:.4f})")

    def settle(self, tenant: str, scopes: list[tuple[str, float]], reserved: float, actual: float) -> None:
        for scope, limit in scopes:
            self._ensure(scope, tenant, limit)
            self.store.execute("UPDATE llm_budgets SET reserved_usd=CASE WHEN reserved_usd>? THEN reserved_usd-? ELSE 0 END, spent_usd=spent_usd+?, "
                               "updated_at=? WHERE scope_key=?", (reserved, reserved, actual, iso(now()), scope))
            if actual > reserved > 0:       # the provider billed more than the upper estimate (for example hidden reasoning tokens)
                self.store.audit(tenant, "gateway", "system", "budget_estimate_exceeded", "budget", scope, {"reserved": reserved, "actual": actual})
            if limit > 0 and self.store.execute("UPDATE llm_budgets SET alerted=1 WHERE scope_key=? AND alerted=0 AND spent_usd>=?", (scope, ALERT_AT * limit)):
                self.store.audit(tenant, "gateway", "system", "budget_alert_80pct", "budget", scope, {"limit": limit, "spent": self.row(scope)["spent_usd"]})
