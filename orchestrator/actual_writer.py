"""
The one write path into Actual Budget: add a single transaction.

Everything else Jupiter does with Actual is read-only (``actual_client``: the
Quest Board sync, ``query_budget``, the dashboard's category page). This
module exists for the Light Phone's Budget tool ("I just bought something"),
and it is deliberately narrow:

- It can only **insert one transaction** into an account that already
  exists, is not deleted and is not closed, with an existing, visible,
  non-income category (or none; none for an off-budget account). It never
  updates or deletes anything, never runs Actual's rules, never creates an
  account or a category, and never makes a transfer.
- Accounts and categories are passed **by id**, checked against the live
  budget. actualpy's ``create_transaction()`` would create a category from a
  mistyped name, so ``create_transaction_from_ids`` is used, with
  ``process_payee=False`` (a payee is set as a plain field, so it can never
  turn the transaction into a transfer).
- The payee is matched by name (``casefold``) among the non-transfer payees;
  a new name becomes a new payee, as when typing one in Actual.
- **Durable dedupe on Jupiter, not in Actual:** the caller passes a
  ``dedupe_key`` (``<device id>:<client_msg_id>``), recorded in
  ``state_store``'s ``light_budget_writes`` (90 days): 'pending' with the new
  transaction's id just before Actual's commit, 'done' right after. The same key
  again: 'done' is answered with that transaction without contacting Actual;
  'pending' (the commit failed, timed out, or the process died around it) looks
  that transaction id up in a fresh download, deleted rows included: there =
  a duplicate, absent = written now. So a resend never writes a purchase twice,
  across restarts, timeouts and an outbox that waited a week. The transaction
  itself carries no imported id, on purpose: Actual's bank-sync matching skips a
  transaction that has one, so the bank's copy of the purchase would land as a
  second row. Without it, a bank sync or import merges into the phone's entry,
  as with any entry typed in Actual.
- **Off by default:** ``ACTUAL_WRITE_ENABLED`` (the route checks it; so does
  ``add_transaction``).
- **Bounded:** ``add_transaction_async`` gives the whole job DEADLINE_SECONDS,
  inside the phone's 25 s request timeout (and the edge's 40 s), then raises
  ``ActualSyncBusy`` / ``asyncio.TimeoutError`` (the route answers 503 and the
  phone retries; the dedupe makes that safe).

It reuses ``actual_client``'s guarantees rather than its own:
``_confine_actualpy`` runs before the budget download (server-supplied
migration SQL stays confined to the temp copy), the copy lives in a
``TemporaryDirectory`` with the same prefix (``cleanup_stale_tempdirs`` sweeps
a killed one), and the work runs through ``actual_client.run_exclusive`` on
the sync's single worker, so only one Actual operation ever runs at a time.
``Actual.commit()`` is called exactly once per new transaction; it sends only
the new rows' changes to the server.

Only ``routes_light_budget`` may import this module (a CI test): no LLM tool
writes to Actual. Logs carry ids, result codes and exception types, never the
payee, category or account names, notes or amounts.
"""

from __future__ import annotations

import asyncio
import datetime as _dt
import functools
import logging
import tempfile
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from orchestrator import actual_client, state_store
from orchestrator.config import settings

logger = logging.getLogger(__name__)

# The whole job (waiting for another write or a sync, the download, the commit). The phone's
# HTTP client gives up after 25 s; a real write takes ~1-4 s.
DEADLINE_SECONDS = 20.0
# Of that, the write itself is always left at least this long (a running sync is waited for
# only until DEADLINE_SECONDS - MIN_WRITE_SECONDS).
MIN_WRITE_SECONDS = 8.0

_write_lock = asyncio.Lock()


class ActualNoSyncGroup(RuntimeError):
    """The budget file has no sync group: actualpy would commit to the temp copy only."""


class ActualWriteRefused(ValueError):
    """The budget says no: ``code`` is one of unknown_account, closed_account,
    unknown_category, category_not_allowed, writes_disabled."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class WriteResult:
    id: str
    duplicate: bool


def writes_enabled() -> bool:
    return bool(settings.actual_write_enabled) and actual_client.is_configured()


def add_transaction(
    *,
    account_id: str,
    category_id: str | None,
    payee: str,
    amount_cents: int,
    date: _dt.date,
    notes: str,
    dedupe_key: str,
) -> WriteResult:
    """Insert one transaction. Blocking: call ``add_transaction_async``.

    ``amount_cents`` is signed (negative = money out). Raises
    ``ActualWriteRefused`` when the budget refuses it; actualpy / network
    errors and ``ActualSandboxError`` propagate.
    """
    if not writes_enabled():
        raise ActualWriteRefused("writes_disabled")
    # Already written (a resend): answered without contacting Actual.
    record = state_store.light_budget_write_get(dedupe_key)
    if record is not None and record["state"] == "done":
        return WriteResult(id=record["txn_id"], duplicate=True)

    from actual import Actual
    from actual.database import Accounts, Categories, Payees, Transactions
    from actual.queries import create_payee, create_transaction_from_ids
    from sqlmodel import select

    # Before Actual(...): its __enter__ downloads the budget and runs the server's migration SQL.
    actual_client._confine_actualpy(Actual)

    import httpx

    with (
        tempfile.TemporaryDirectory(prefix=actual_client._TMP_PREFIX) as data_dir,
        Actual(
            base_url=settings.actual_server_url.rstrip("/"),
            password=settings.actual_password,
            file=settings.actual_budget_file,
            encryption_password=settings.actual_encryption_password or None,
            data_dir=data_dir,
            timeout=httpx.Timeout(actual_client._HTTP_TIMEOUT[1], connect=actual_client._HTTP_TIMEOUT[0]),
        ) as actual,
    ):
        s = actual.session

        # Sent before, outcome unknown: did Actual take it? (Deleted there since = it did.)
        if (
            record is not None
            and s.exec(select(Transactions).where(Transactions.id == record["txn_id"])).first() is not None
        ):
            state_store.light_budget_write_put(dedupe_key, record["txn_id"], "done")
            return WriteResult(id=record["txn_id"], duplicate=True)

        account = s.exec(select(Accounts).where(Accounts.id == account_id, Accounts.tombstone == 0)).first()
        if account is None:
            raise ActualWriteRefused("unknown_account")
        if getattr(account, "closed", 0):
            raise ActualWriteRefused("closed_account")
        if category_id:
            if getattr(account, "offbudget", 0):
                raise ActualWriteRefused("category_not_allowed")
            category = s.exec(select(Categories).where(Categories.id == category_id, Categories.tombstone == 0)).first()
            # Only what the phone is offered (routes_light_budget leaves income and hidden out).
            if category is None or getattr(category, "is_income", 0) or getattr(category, "hidden", False):
                raise ActualWriteRefused("unknown_category")

        # casefold in Python: SQLite's lower() folds ASCII only ("CAFÉ" vs "café").
        wanted = payee.casefold()
        payee_row: Any = next(
            (
                p
                for p in s.exec(
                    select(Payees).where(Payees.tombstone == 0, Payees.transfer_acct.is_(None)).order_by(Payees.id)
                ).all()
                if (p.name or "").casefold() == wanted
            ),
            None,
        )
        if payee_row is None:
            payee_row = create_payee(s, payee)

        t = create_transaction_from_ids(
            s,
            date,
            account_id,
            payee_row.id,
            notes or None,
            category_id or None,
            Decimal(amount_cents) / 100,
            process_payee=False,
        )
        new_id = str(t.id)
        # actualpy's commit() only pushes to the server when the file has a sync group;
        # without one it would commit to the temp copy and "succeed" with nothing sent.
        if not actual.file.group_id:
            raise ActualNoSyncGroup("the budget file has no sync group: nothing would reach the server")
        # Before the commit: if it fails after Actual took the change, a resend finds it.
        state_store.light_budget_write_put(dedupe_key, new_id, "pending")
        actual.commit()
        try:
            state_store.light_budget_write_put(dedupe_key, new_id, "done")
        except Exception as e:  # noqa: BLE001 — it's in Actual; 'pending' makes a resend look it up
            # log-safe: an exception type name and a transaction id (random, not user content)
            logger.error("[ACTUAL] Wrote transaction %s but couldn't mark it done: %s", new_id, type(e).__name__)
    return WriteResult(id=new_id, duplicate=False)


async def add_transaction_async(
    *,
    account_id: str,
    category_id: str | None,
    payee: str,
    amount_cents: int,
    date: _dt.date,
    notes: str,
    dedupe_key: str,
) -> WriteResult:
    """``add_transaction`` on the sync's single worker, one write at a time, within DEADLINE_SECONDS.

    Another write or a running sync is waited for while time allows, else
    ``ActualSyncBusy``. A write still running at the deadline raises
    ``asyncio.TimeoutError`` while its thread finishes: a resend with the
    same ``dedupe_key`` then waits for it and comes back as a duplicate.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + DEADLINE_SECONDS
    try:
        await asyncio.wait_for(_write_lock.acquire(), timeout=DEADLINE_SECONDS - MIN_WRITE_SECONDS)
    except TimeoutError:
        raise actual_client.ActualSyncBusy("another Light Phone write is still running") from None
    try:
        call = functools.partial(
            add_transaction,
            account_id=account_id,
            category_id=category_id,
            payee=payee,
            amount_cents=amount_cents,
            date=date,
            notes=notes,
            dedupe_key=dedupe_key,
        )
        return await actual_client.run_exclusive(call, deadline=deadline, wait_until=deadline - MIN_WRITE_SECONDS)
    finally:
        _write_lock.release()
