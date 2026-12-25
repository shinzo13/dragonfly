from __future__ import annotations

import json
import logging
import os
import re
import threading
import traceback
from dataclasses import asdict
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx

from .api import (
    AuthExpired,
    Balance,
    Batch,
    Blockade,
    Patch,
    Question,
    RunReport,
    SourceResult,
    Split,
    Stored,
    Tx,
)
from .cron import next_after
from .firefly import Firefly, FireflyError
from .manifest import Manifest, discover, load_module
from .store import Store, now

log = logging.getLogger("ffsync")
WORD = re.compile(r"[\w']+", re.UNICODE)
LOOKBACK_DAYS = 3
RATE_LIMITED = 429
RETRY_UNTIL = "__retry_until"
NOT_FOUND = 404
BLOCKADE_TAG = "blockade"
BLOCKED_TAG = "blockade-item"
BLOCKADE_TITLE = "Blockades"


def payee_key(payee: str, rule: str) -> str:
    text = payee.strip().lower()
    if rule == "none":
        return ""
    if rule == "first_word":
        words = WORD.findall(text)
        return words[0] if words else ""
    return text


def retry_until(header: str | None, at: datetime) -> datetime | None:
    if not header:
        return None
    text = header.strip()
    if text.isdigit():
        until = at + timedelta(seconds=int(text))
    else:
        try:
            until = parsedate_to_datetime(text)
        except ValueError:
            return None
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
    return until if until > at else None


def paid_at(tx: Tx) -> str | None:
    return tx.at.astimezone(UTC).isoformat(timespec="seconds") if tx.at else None


def paid_before(item, moment: datetime) -> bool:
    if item["at"]:
        return datetime.fromisoformat(item["at"]) < moment
    # no time known: the purchase could be as late as the end of its day
    next_day = date.fromisoformat(item["booked"]) + timedelta(days=1)
    return datetime.combine(next_day, time.min).astimezone() < moment


class Ctx:
    def __init__(self, core: Core, manifest: Manifest):
        self.core = core
        self.manifest = manifest
        self.plugin = manifest.id
        row = core.store.cursor(manifest.id)
        self.cursor = row["cursor"] if row else None
        last_ok = row["last_ok"] if row and row["last_ok"] else None
        start = datetime.fromisoformat(last_ok).date() if last_ok else date.today() - timedelta(days=30)
        self.since = start - timedelta(days=LOOKBACK_DAYS)
        self.firefly = core.firefly
        self.write = core.firefly if manifest.kind == "hook" else None
        self.data = core.data / "plugins" / manifest.id
        self.data.mkdir(parents=True, exist_ok=True)
        self.asked = 0

    def secret(self, key: str) -> str:
        path = self.core.secret_path(self.plugin, key)
        if not path.exists():
            raise KeyError(f"{self.plugin}: secret {key} is not set")
        return path.read_text().strip()

    def set_secret(self, key: str, value: str) -> None:
        self.core.write_secret(self.plugin, key, value)

    def setting(self, key: str, default: Any = None) -> Any:
        raw = self.core.store.setting(self.plugin, key)
        return json.loads(raw) if raw is not None else default

    def log(self, message: str, **fields: Any) -> None:
        log.info("[%s] %s %s", self.plugin, message, fields or "")

    def ask(self, question: Question) -> None:
        if self.core.store.ask(self.plugin, question.type, question.text, question.payload, question.key):
            self.asked += 1

    def resolve(self, key: str) -> None:
        self.core.store.run(
            "update questions set answered = ?, answer = ? where source = ? and key = ? and answered is null",
            now(),
            json.dumps({"resolved_by": self.plugin}),
            self.plugin,
            key,
        )


class Core:
    def __init__(self, plugins: Path, data: Path, firefly: Firefly):
        self.plugins_dir = plugins
        self.data = data
        self.firefly = firefly
        self.store = Store(data / "state.sqlite")
        self.run_lock = threading.Lock()
        self.reload()

    def reload(self) -> None:
        self.manifests, self.errors = discover(self.plugins_dir)
        self.modules: dict[str, Any] = {}
        for manifest in list(self.manifests):
            try:
                self.modules[manifest.id] = load_module(manifest).plugin
            except Exception as error:
                self.errors.append(f"{manifest.id}: {error}")
                self.manifests.remove(manifest)

    def manifest(self, plugin_id: str) -> Manifest | None:
        return next((m for m in self.manifests if m.id == plugin_id), None)

    def of_kind(self, kind: str) -> list[Manifest]:
        return [m for m in self.manifests if m.kind == kind]

    def secret_path(self, plugin: str, key: str) -> Path:
        return self.data / "secrets" / plugin / key

    def write_secret(self, plugin: str, key: str, value: str) -> None:
        path = self.secret_path(plugin, key)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(path.parent, 0o700)
        os.chmod(path.parent.parent, 0o700)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as file:
            file.write(value)

    def run_ready(self, manifest: Manifest) -> str | None:
        row = self.store.cursor(manifest.id)
        if manifest.min_interval and row and row["last_run"]:
            wait = datetime.fromisoformat(row["last_run"]) + timedelta(seconds=manifest.min_interval) - datetime.now(UTC)
            if wait.total_seconds() > 0:
                return f"wait {int(wait.total_seconds())} s more"
        return None

    def waiting(self, source: str, at: datetime) -> bool:
        raw = self.store.setting(source, RETRY_UNTIL)
        return raw is not None and at < datetime.fromisoformat(json.loads(raw))

    def run(self, only: list[str] | None = None) -> RunReport:
        if not self.run_lock.acquire(blocking=False):
            raise RuntimeError("a run is already going")
        try:
            return self._run(only)
        finally:
            self.run_lock.release()

    def _run(self, only: list[str] | None) -> RunReport:
        report = RunReport(started=datetime.now(UTC))
        run_id = self.store.run("insert into runs (started) values (?)", now())
        for manifest in self.of_kind("hook"):
            if manifest.phase == "before":
                try:
                    self.modules[manifest.id].run(Ctx(self, manifest), report)
                except Exception as error:
                    report.sources.append(SourceResult(source=manifest.id, ok=False, error=str(error)))
        sources = [m for m in self.of_kind("source") if only is None or m.id in only]
        for manifest in sources:
            report.sources.append(self._source(manifest, report))
        if report.created:
            self._enrich(report.created)
            self._match(report.created)
        try:
            self._divide_blockades()
        except Exception as error:
            log.warning("[blockades] %s", traceback.format_exc())
            report.sources.append(SourceResult(source="blockades", ok=False, error=str(error)))
        self._expire()
        for manifest in self.of_kind("hook"):
            if manifest.phase == "before":
                continue
            try:
                self.modules[manifest.id].run(Ctx(self, manifest), report)
            except Exception as error:
                report.sources.append(SourceResult(source=manifest.id, ok=False, error=str(error)))
        report.questions = len(self.store.all("select id from questions where answered is null"))
        ok = all(s.ok for s in report.sources)
        self.store.run(
            "update runs set finished = ?, ok = ?, report = ? where id = ?",
            now(),
            int(ok),
            json.dumps(
                {
                    "sources": [asdict(s) for s in report.sources],
                    "created": len(report.created),
                    "questions": report.questions,
                }
            ),
            run_id,
        )
        return report

    def _source(self, manifest: Manifest, report: RunReport) -> SourceResult:
        result = SourceResult(source=manifest.id, ok=True)
        blocked = self.run_ready(manifest)
        if blocked:
            return SourceResult(source=manifest.id, ok=False, error=blocked)
        ctx = Ctx(self, manifest)
        self.store.run("delete from settings where source = ? and key = ?", manifest.id, RETRY_UNTIL)
        try:
            if self.store.setting(manifest.id, "__seeded") is None:
                self._seed(manifest)
            batch: Batch = self.modules[manifest.id].fetch(ctx)
            for tx in batch.final:
                self._final(manifest, tx, result, report)
            if manifest.replace_provisional:
                self._replace(manifest, batch.provisional, result, report)
            else:
                for tx in batch.provisional:
                    self._provisional(manifest, tx, result, report)
            self._record_blockades(manifest, batch.blockades)
            for balance in batch.balances:
                self._balance(manifest, ctx, balance, result, report)
            self.store.mark_run(manifest.id, True, batch.cursor)
        except Exception as error:
            result.ok = False
            if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == RATE_LIMITED:
                self._rejected(manifest, error.response, result)
                return result
            result.error = f"{type(error).__name__}: {error}"
            log.warning("[%s] %s", manifest.id, traceback.format_exc())
            self.store.mark_run(manifest.id, False)
            if isinstance(error, AuthExpired):
                self.store.run("insert or replace into auth values (?, ?)", manifest.id, now())
        return result

    def _rejected(self, manifest: Manifest, response: httpx.Response, result: SourceResult) -> None:
        at = datetime.now(UTC)
        until = retry_until(response.headers.get("retry-after"), at)
        if until:
            self.store.set_setting(manifest.id, RETRY_UNTIL, until.isoformat())
        retry = next_after(manifest.cron, max(at, until or at)) if manifest.cron else until
        result.rejected = True
        result.retry_at = retry.isoformat() if retry else None
        result.error = f"Refused by the bank, next try {retry:%Y-%m-%d %H:%M} UTC" if retry else "Refused by the bank, try again by hand"
        log.info("[%s] %s", manifest.id, result.error)
        self.store.mark_run(manifest.id, False)

    def _seed(self, manifest: Manifest) -> None:
        horizon = (date.today() - timedelta(days=max(manifest.expire_days, 40))).isoformat()
        for account in manifest.accounts.values():
            for group in self.firefly.all(f"/v1/accounts/{account['firefly_id']}/transactions", start=horizon, end=date.today().isoformat()
            ):
                splits = group["attributes"]["transactions"]
                split = splits[0]
                if not any(part.get("external_id") for part in splits):
                    mine = split["source_id"] == account["firefly_id"]
                    side = "debit" if mine else "credit"
                    if split["type"] == "transfer" and not mine and split.get("foreign_amount"):
                        amount = sum(Decimal(part["foreign_amount"]) for part in splits)
                    else:
                        amount = sum(Decimal(part["amount"]) for part in splits)
                    self.store.run(
                        "insert or ignore into seen_loose values (?, ?, ?, ?, ?, ?, 0)",
                        group["id"],
                        account["firefly_id"],
                        side,
                        str(amount.normalize()),
                        split["date"][:10],
                        int(split["type"] == "transfer"),
                    )
                for part in splits:
                    if part.get("external_id"):
                        self.store.run(
                            "insert or ignore into seen values (?, ?, ?)", part["external_id"], group["id"], manifest.id
                        )
                external = split.get("external_id")
                if not external:
                    continue
                prefix = manifest.provisional_prefix
                if prefix and external.startswith(prefix):
                    side = "debit" if split["source_id"] == account["firefly_id"] else "credit"
                    payee = split.get("destination_name") if side == "debit" else split.get("source_name")
                    self.store.run(
                        """insert or ignore into provisional (firefly_id, source, account, side, amount, payee, booked, external_id)
                           values (?, ?, ?, ?, ?, ?, ?, ?)""",
                        group["id"],
                        manifest.id,
                        account["firefly_id"],
                        side,
                        str(sum(Decimal(s["amount"]) for s in group["attributes"]["transactions"]).normalize()),
                        payee or "",
                        split["date"][:10],
                        external,
                    )
        self.store.set_setting(manifest.id, "__seeded", now())
        log.info("[%s] seeded from Firefly", manifest.id)

    def _known(self, manifest: Manifest, tx: Tx) -> bool:
        if self.store.written(tx.external_id):
            return True
        legacy = getattr(self.modules[manifest.id], "legacy_ids", None)
        ids = [tx.external_id, *(legacy(tx) if legacy else [])]
        if any(self.store.one("select 1 from seen where external_id = ?", i) for i in ids):
            return True
        account = self._account(manifest, tx.account)
        row = self.store.one(
            """select firefly_id from seen_loose
               where used = 0 and account = ? and side = ? and amount = ?
                 and booked between ? and ?
               order by booked limit 1""",
            account,
            tx.side,
            str(tx.amount.normalize()),
            (tx.booked - timedelta(days=max(manifest.settle_days, 1))).isoformat(),
            (tx.booked + timedelta(days=1)).isoformat(),
        )
        if not row:
            return False
        self.store.run("update seen_loose set used = 1 where firefly_id = ? and account = ?", row["firefly_id"], account)
        self.store.remember(tx.external_id, row["firefly_id"], manifest.id)
        return True

    def _account(self, manifest: Manifest, key: str) -> str:
        account = manifest.accounts.get(key)
        if not account:
            raise KeyError(f"{manifest.id}: account {key} is not in the manifest")
        return account["firefly_id"]

    def _with_rules(self, tx: Tx) -> Tx:
        if tx.category or tx.splits:
            return tx
        row = self.store.one("select category from rules where payee = ?", payee_key(tx.payee, "full"))
        if row:
            tx.category = row["category"]
        return tx

    def _final(self, manifest: Manifest, tx: Tx, result: SourceResult, report: RunReport) -> None:
        if self._known(manifest, tx):
            result.skipped += 1
            return
        open_one = self._find_provisional(manifest, tx)
        if open_one:
            self.firefly.settle(open_one["firefly_id"], tx)
            with self.store.tx() as db:
                db.execute("update provisional set open = 0 where firefly_id = ?", (open_one["firefly_id"],))
                db.execute(
                    "insert or replace into written values (?, ?, ?, ?)",
                    (tx.external_id, open_one["firefly_id"], manifest.id, now()),
                )
            result.settled += 1
            return
        firefly_id = self.firefly.create(self._with_rules(tx), self._account(manifest, tx.account))
        self.firefly.upload(firefly_id, tx.attachments)
        self.store.remember(tx.external_id, firefly_id, manifest.id)
        report.created.append(Stored(tx=tx, source=manifest.id, firefly_id=firefly_id, provisional=False))
        result.created += 1

    def _attach_target(self, manifest: Manifest, tx: Tx, account_id: str) -> tuple[str | None, bool]:
        key = payee_key(tx.payee, manifest.payee_prefix)

        def payee_ok(payee: str) -> bool:
            return manifest.payee_prefix == "none" or payee_key(payee, manifest.payee_prefix) == key

        for row in self.store.all(
            """select * from provisional where open = 1 and source != ? and account = ? and side = ? and amount = ?
               order by booked, rowid""",
            manifest.id,
            account_id,
            tx.side,
            str(tx.amount.normalize()),
        ):
            other = self.manifest(row["source"])
            if self._replaced(row):
                continue
            days = max(manifest.settle_days, other.settle_days if other else 0)
            if abs((date.fromisoformat(row["booked"]) - tx.booked).days) <= days and payee_ok(row["payee"]):
                return row["firefly_id"], False
        sharing = [m for m in self.of_kind("source") if any(a["firefly_id"] == account_id for a in m.accounts.values())]
        widest = max([m.settle_days for m in sharing] + [manifest.settle_days])
        groups = self.firefly.all(
            f"/v1/accounts/{account_id}/transactions",
            start=tx.booked.isoformat(),
            end=(tx.booked + timedelta(days=widest)).isoformat(),
            type="withdrawal" if tx.side == "debit" else "deposit",
        )
        for group in sorted(groups, key=lambda g: g["attributes"]["transactions"][0]["date"]):
            splits = group["attributes"]["transactions"]
            split = splits[0]
            if len(splits) > 1 or Decimal(split["amount"]) != tx.amount:
                continue
            if self.store.one("select 1 from provisional where firefly_id = ? and open = 1", group["id"]):
                continue
            if self.store.one("select 1 from blockades where firefly_id = ?", group["id"]):
                continue
            if self.store.one("select 1 from written where firefly_id = ? and source = ?", group["id"], manifest.id):
                continue
            payee = split["destination_name"] if tx.side == "debit" else split["source_name"]
            if not payee_ok(payee or ""):
                continue
            owner = self.store.one("select source from written where firefly_id = ?", group["id"])
            owner_m = self.manifest(owner["source"]) if owner else None
            days = owner_m.settle_days if owner_m else widest
            if date.fromisoformat(split["date"][:10]) <= tx.booked + timedelta(days=days):
                return group["id"], True
        return None, False

    def _find_provisional(self, manifest: Manifest, tx: Tx):
        candidates = self.store.all(
            """select * from provisional
               where open = 1 and account = ? and side = ? and amount = ?
               order by booked, rowid""",
            self._account(manifest, tx.account),
            tx.side,
            str(tx.amount.normalize()),
        )
        key = payee_key(tx.payee, manifest.payee_prefix)
        for row in candidates:
            if self._replaced(row):
                continue
            booked = date.fromisoformat(row["booked"])
            if not (booked <= tx.booked <= booked + timedelta(days=manifest.settle_days)):
                continue
            if manifest.payee_prefix != "none" and payee_key(row["payee"], manifest.payee_prefix) != key:
                continue
            return row
        return None

    def _provisional(self, manifest: Manifest, tx: Tx, result: SourceResult, report: RunReport) -> None:
        if self._known(manifest, tx):
            if tx.at:
                self.store.run("update provisional set at = ? where external_id = ? and at is null", paid_at(tx), tx.external_id)
            result.skipped += 1
            return
        account_id = self._account(manifest, tx.account)
        target, is_final = self._attach_target(manifest, tx, account_id)
        if target:
            # the same purchase is already stored (a block of another source, or the booking): lay this one over it
            self.firefly.attach(target, tx, account_id, move_date=is_final)
            self.firefly.upload(target, tx.attachments)
            self.store.remember(tx.external_id, target, manifest.id)
            result.settled += 1
            return
        self._create_provisional(manifest, tx, result, report)

    def _create_provisional(self, manifest: Manifest, tx: Tx, result: SourceResult, report: RunReport) -> None:
        account_id = self._account(manifest, tx.account)
        firefly_id = self.firefly.create(self._with_rules(tx), account_id)
        self.firefly.upload(firefly_id, tx.attachments)
        with self.store.tx() as db:
            db.execute(
                "insert or replace into written values (?, ?, ?, ?)", (tx.external_id, firefly_id, manifest.id, now())
            )
            db.execute(
                """insert or replace into provisional (firefly_id, source, account, side, amount, payee, booked, external_id, at)
                   values (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    firefly_id,
                    manifest.id,
                    account_id,
                    tx.side,
                    str(tx.amount.normalize()),
                    tx.payee,
                    tx.booked.isoformat(),
                    tx.external_id,
                    paid_at(tx),
                ),
            )
        report.created.append(Stored(tx=tx, source=manifest.id, firefly_id=firefly_id, provisional=True))
        result.created += 1

    def _replace(self, manifest: Manifest, txs: list[Tx], result: SourceResult, report: RunReport) -> None:
        current = {row["external_id"]: row for row in self.store.all("select * from provisional where open = 1 and source = ?", manifest.id)}
        for tx in txs:
            row = current.pop(tx.external_id, None)
            if not row:
                self.store.run("delete from written where external_id = ?", tx.external_id)
                self._create_provisional(manifest, tx, result, report)
                continue
            if Decimal(row["amount"]) == tx.amount and row["booked"] == tx.booked.isoformat():
                result.skipped += 1
                continue
            self.firefly.reprice(row["firefly_id"], tx)
            self.store.run(
                "update provisional set amount = ?, booked = ?, payee = ? where firefly_id = ?",
                str(tx.amount.normalize()),
                tx.booked.isoformat(),
                tx.payee,
                row["firefly_id"],
            )
            result.settled += 1
        for row in current.values():
            self.firefly.delete(row["firefly_id"])
            with self.store.tx() as db:
                db.execute("delete from provisional where firefly_id = ?", (row["firefly_id"],))
                db.execute("delete from written where firefly_id = ?", (row["firefly_id"],))

    def _record_blockades(self, manifest: Manifest, blockades: list[Blockade]) -> None:
        held = {b.account: b for b in blockades if b.amount > 0}
        for row in self.store.all("select account from blockades where source = ?", manifest.id):
            if row["account"] not in held:
                self.store.run("update blockades set held = '0' where source = ? and account = ?", manifest.id, row["account"])
        for blockade in held.values():
            self._account(manifest, blockade.account)
            self.store.run(
                """insert into blockades (source, account, firefly_id, amount, booked, held, at, currency)
                   values (?, ?, '', '0', ?, ?, ?, ?)
                   on conflict(source, account) do update set held = excluded.held, at = excluded.at, currency = excluded.currency""",
                manifest.id,
                blockade.account,
                date.today().isoformat(),
                str(blockade.amount.normalize()),
                now(),
                blockade.currency,
            )

    def _divide_blockades(self) -> None:
        for row in self.store.all("select * from provisional where blocked = 1 and open = 0"):
            self._set_blocked(row, False)
        for row in self.store.all("select * from blockades"):
            manifest = self.manifest(row["source"])
            if manifest:
                self._divide_blockade(manifest, row)

    def _divide_blockade(self, manifest: Manifest, row) -> None:
        # the newest receipts first: an older one is the likelier to be booked by now
        rest = Decimal(row["held"])
        synced = datetime.fromisoformat(row["at"]) if row["at"] else None
        for item in self.store.all(
            """select * from provisional where open = 1 and side = 'debit' and account = ? and source != ?
               order by booked desc, rowid desc""",
            self._account(manifest, row["account"]),
            manifest.id,
        ):
            if self._replaced(item):
                continue
            amount = Decimal(item["amount"])
            blocked = bool(synced) and paid_before(item, synced) and amount <= rest
            if blocked:
                rest -= amount
            if blocked != bool(item["blocked"]):
                self._set_blocked(item, blocked)
        self._write_lump(manifest, row, rest)

    def _set_blocked(self, item, blocked: bool) -> None:
        try:
            self.firefly.set_tag(item["firefly_id"], BLOCKED_TAG, blocked)
        except FireflyError as error:
            if error.status != NOT_FOUND:
                raise
            self.store.run("update provisional set open = 0, blocked = 0 where firefly_id = ?", item["firefly_id"])
            return
        self.store.run("update provisional set blocked = ? where firefly_id = ?", int(blocked), item["firefly_id"])

    def _write_lump(self, manifest: Manifest, row, amount: Decimal) -> None:
        key = (row["source"], row["account"])
        firefly_id = row["firefly_id"]
        if amount <= 0:
            if firefly_id:
                try:
                    self.firefly.delete(firefly_id)
                except FireflyError as error:
                    if error.status != NOT_FOUND:
                        raise
            if Decimal(row["held"]) > 0:
                self.store.run("update blockades set firefly_id = '', amount = '0' where source = ? and account = ?", *key)
            else:
                self.store.run("delete from blockades where source = ? and account = ?", *key)
            return
        booked = date.today()
        if firefly_id and Decimal(row["amount"]) == amount and row["booked"] == booked.isoformat():
            return
        account_id = self._account(manifest, row["account"])
        tx = Tx(
            external_id=f"{manifest.id}:blockade:{row['account']}",
            account=row["account"],
            side="debit",
            amount=amount,
            currency=row["currency"] or self.firefly.account_currency(account_id),
            booked=booked,
            payee=BLOCKADE_TITLE,
            description=BLOCKADE_TITLE,
            splits=[Split(amount=amount, description=BLOCKADE_TITLE, tags=[BLOCKADE_TAG])],
        )
        if firefly_id:
            try:
                self.firefly.reprice(firefly_id, tx)
            except FireflyError as error:
                if error.status != NOT_FOUND:
                    raise
                firefly_id = ""
        if not firefly_id:
            firefly_id = self.firefly.create(tx, account_id)
        self.store.run(
            "update blockades set firefly_id = ?, amount = ?, booked = ? where source = ? and account = ?",
            firefly_id,
            str(amount.normalize()),
            booked.isoformat(),
            *key,
        )

    def _balance(self, manifest: Manifest, ctx: Ctx, balance: Balance, result: SourceResult, report: RunReport) -> None:
        account_id = self._account(manifest, balance.account)
        tolerance = Decimal(manifest.gap_tolerance)
        gap = balance.amount - self.firefly.account_balance(account_id)
        if abs(gap) <= tolerance:
            return
        explainer = getattr(self.modules[manifest.id], "explain_gap", None)
        if explainer:
            for tx in explainer(ctx, balance.account, gap):
                self._final(manifest, tx, result, report)
            gap = balance.amount - self.firefly.account_balance(account_id)
        if abs(gap) > tolerance:
            self.store.ask(
                manifest.id,
                "unexplained_gap",
                f"{manifest.name}: the bank says {balance.amount} {balance.currency}, Firefly is off by {gap}",
                {"account": balance.account, "firefly_id": account_id, "gap": str(gap), "currency": balance.currency},
                f"gap:{account_id}",
            )

    def _enrich(self, created: list[Stored]) -> None:
        for manifest in self.of_kind("enricher"):
            ctx = Ctx(self, manifest)
            for stored in created:
                try:
                    patch: Patch | None = self.modules[manifest.id].enrich(ctx, stored)
                    if patch:
                        owner = self.manifest(stored.source)
                        account = self._account(owner, stored.tx.account) if owner else ""
                        self.firefly.patch(stored.firefly_id, stored.tx, account, patch)
                except Exception:
                    log.warning("[%s] %s", manifest.id, traceback.format_exc())

    def _match(self, created: list[Stored]) -> None:
        for manifest in self.of_kind("matcher"):
            ctx = Ctx(self, manifest)
            try:
                merges = self.modules[manifest.id].match(ctx, created, self._recent(manifest, created))
            except Exception:
                log.warning("[%s] %s", manifest.id, traceback.format_exc())
                continue
            merged: set[str] = set()
            for merge in merges:
                out_m, in_m = self.manifest(merge.out.source), self.manifest(merge.into.source)
                if not out_m or not in_m or {merge.out.firefly_id, merge.into.firefly_id} & merged:
                    continue
                merged |= {merge.out.firefly_id, merge.into.firefly_id}
                description = merge.description or f"{merge.out.tx.payee} → {merge.into.tx.payee}"
                new_id = self.firefly.transfer(
                    merge.out.tx,
                    self._account(out_m, merge.out.tx.account),
                    merge.into.tx,
                    self._account(in_m, merge.into.tx.account),
                    description,
                    merge.booked,
                )
                for part in (merge.out, merge.into):
                    self.firefly.delete(part.firefly_id)
                    self.store.remember(part.tx.external_id, new_id, part.source)

    def _recent(self, matcher: Manifest, created: list[Stored]) -> list[Stored]:
        if not matcher.lookback_days:
            return []
        fresh = {s.firefly_id for s in created}
        cutoff = (datetime.now(UTC) - timedelta(days=matcher.lookback_days)).isoformat(timespec="seconds")
        out: list[Stored] = []
        for row in self.store.all(
            """select firefly_id, external_id, source, max(at) from written
               where at >= ? group by firefly_id""",
            cutoff,
        ):
            source = self.manifest(row["source"])
            if row["firefly_id"] in fresh or not source:
                continue
            try:
                group = self.firefly.get(f"/v1/transactions/{row['firefly_id']}")["data"]
            except FireflyError:
                continue
            splits = group["attributes"]["transactions"]
            split = splits[0]
            if split["type"] not in ("withdrawal", "deposit") or len(splits) > 1:
                continue
            side = "debit" if split["type"] == "withdrawal" else "credit"
            mine = split["source_id"] if side == "debit" else split["destination_id"]
            key = next((k for k, a in source.accounts.items() if a["firefly_id"] == mine), None)
            if key is None:
                continue
            tx = Tx(
                external_id=row["external_id"],
                account=key,
                side=side,
                amount=Decimal(split["amount"]),
                currency=split["currency_code"],
                booked=date.fromisoformat(split["date"][:10]),
                payee=(split["destination_name"] if side == "debit" else split["source_name"]) or "",
                description=split["description"],
                foreign_amount=Decimal(split["foreign_amount"]) if split.get("foreign_amount") else None,
                foreign_currency=split.get("foreign_currency_code"),
                category=split.get("category_name"),
                notes=split.get("notes"),
            )
            provisional = bool(self.store.one("select 1 from provisional where firefly_id = ? and open = 1", row["firefly_id"]))
            out.append(Stored(tx=tx, source=source.id, firefly_id=row["firefly_id"], provisional=provisional))
        return out

    def _replaced(self, row) -> bool:
        owner = self.manifest(row["source"])
        return bool(owner and owner.replace_provisional)

    def _expire(self) -> None:
        for manifest in self.of_kind("source"):
            if manifest.replace_provisional:
                continue
            limit = (date.today() - timedelta(days=manifest.expire_days)).isoformat()
            for row in self.store.all(
                "select * from provisional where open = 1 and source = ? and booked < ?", manifest.id, limit
            ):
                self.store.ask(
                    manifest.id,
                    "stale_provisional",
                    f"{row['payee']} {row['amount']} from {row['booked']} never cleared. Delete it?",
                    {"firefly_id": row["firefly_id"], "payee": row["payee"], "amount": row["amount"], "booked": row["booked"]},
                    f"stale:{row['firefly_id']}",
                )

    def answer(self, question_id: int, answer: dict[str, Any]) -> None:
        row = self.store.one("select * from questions where id = ?", question_id)
        if not row or row["answered"]:
            raise KeyError("no such open question")
        payload = json.loads(row["payload"])
        kind = row["type"]
        if kind == "category":
            category = str(answer["category"]).strip()
            self.store.run("insert or replace into rules values (?, ?)", payee_key(payload["payee"], "full"), category)
            if payload.get("firefly_id"):
                self.firefly.set_category(payload["firefly_id"], category)
        elif kind == "stale_provisional":
            if answer.get("action") == "delete":
                self.firefly.delete(payload["firefly_id"])
            self.store.run("update provisional set open = 0 where firefly_id = ?", payload["firefly_id"])
        self.store.run(
            "update questions set answered = ?, answer = ? where id = ?", now(), json.dumps(answer), question_id
        )
