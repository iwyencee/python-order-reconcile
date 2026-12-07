"""Reconcile orders with multiple payments and refunds using integer kopecks."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from dataclasses import dataclass
from io import StringIO
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Iterator
from zipfile import ZIP_DEFLATED, ZipFile

ALIASES = {
    "order_id": {"order_id", "заказ", "номер заказа", "id заказа"},
    "transaction_id": {"transaction_id", "операция", "номер операции", "id операции"},
    "amount": {"amount", "сумма", "сумма руб", "сумма, руб"},
    "customer": {"customer", "клиент", "покупатель"},
}
AMOUNT = re.compile(r"([+-]?)([0-9]{1,12}|[0-9]{1,3}(?: [0-9]{3}){1,3})(?:[,.]([0-9]{1,2}))?")
STATUSES = {
    "paid": "Оплачен", "partial": "Частичная оплата", "overpaid": "Переплата",
    "unpaid": "Нет оплаты", "refunded": "Возврат полностью", "negative": "Возврат больше оплаты",
}


@dataclass(frozen=True)
class InputRow:
    line: int
    key: str
    order_id: str
    raw_amount: str
    customer: str = ""
    shape_error: bool = False


@dataclass(frozen=True)
class Issue:
    table: str
    row: InputRow
    message: str


@dataclass(frozen=True)
class Operation:
    row: InputRow
    amount: int
    linked: bool
    reason: str = ""


@dataclass(frozen=True)
class Order:
    row: InputRow
    expected: int
    operations: tuple[Operation, ...]
    review: bool
    received: int
    refunded: int

    @property
    def net(self) -> int:
        return self.received - self.refunded

    @property
    def balance(self) -> int:
        return self.expected - self.net

    @property
    def status(self) -> str:
        if self.net < 0:
            return "negative"
        if self.net == 0:
            return "refunded" if self.refunded else "unpaid"
        if self.balance > 0:
            return "partial"
        if self.balance < 0:
            return "overpaid"
        return "paid"


@dataclass(frozen=True)
class Report:
    orders: tuple[Order, ...]
    operations: tuple[Operation, ...]
    issues: tuple[Issue, ...]


def parse_amount(value: str) -> int:
    normalized = value.strip().replace("\u00a0", " ").replace("\u202f", " ").removesuffix("₽").strip()
    match = AMOUNT.fullmatch(normalized)
    if not match:
        raise ValueError("Укажите сумму в рублях с точностью до двух знаков.")
    sign, rubles, kopecks = match.groups()
    total = int(rubles.replace(" ", "")) * 100 + int((kopecks or "").ljust(2, "0"))
    return -total if sign == "-" else total


def money(kopecks: int, grouping: bool = True) -> str:
    rubles, cents = divmod(abs(kopecks), 100)
    whole = f"{rubles:,}".replace(",", " ") if grouping else str(rubles)
    sign = "-" if kopecks < 0 else ""
    return f"{sign}{whole},{cents:02d}"


def column_indices(header: list[str], required: set[str]) -> dict[str, int] | None:
    normalized = [cell.strip().casefold() for cell in header]
    indices = {}
    for field in sorted(required | {"customer"}):
        found = [i for i, cell in enumerate(normalized) if cell in ALIASES[field]]
        if len(found) > 1 or (not found and field in required):
            return None
        if found:
            indices[field] = found[0]
    return indices


def read_table(path: Path, table: str) -> list[InputRow]:
    content = path.read_bytes()
    try:
        data = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        data = content.decode("cp1251")

    id_field = "order_id" if table == "orders" else "transaction_id"
    for delimiter in (";", ",", "\t"):
        reader = csv.reader(StringIO(data, newline=""), delimiter=delimiter, strict=True)
        try:
            header = next(reader, [])
        except csv.Error:
            continue
        columns = column_indices(header, {id_field, "order_id", "amount"})
        if columns is not None:
            break
    else:
        raise ValueError(f"{path.name}: проверьте заголовки CSV и разделитель.")

    rows = []
    while True:
        line = reader.line_num + 1
        try:
            cells = next(reader)
        except StopIteration:
            break
        except csv.Error as error:
            raise ValueError(f"{path.name}, строка {line}: {error}") from error
        if not any(cell.strip() for cell in cells):
            continue
        data_row = {name: cells[i].strip() if i < len(cells) else "" for name, i in columns.items()}
        rows.append(InputRow(line, data_row[id_field], data_row["order_id"], data_row["amount"],
                             data_row.get("customer", ""), len(cells) != len(header)))
    return rows


def validate_rows(rows: list[InputRow], table: str, issues: list[Issue]) -> Iterator[tuple[InputRow, int]]:
    counts = Counter(row.key for row in rows if row.key)
    for row in rows:
        errors = []
        if row.shape_error:
            errors.append("Количество полей отличается от заголовка.")
        if not row.key:
            errors.append("Пустой идентификатор.")
        elif counts[row.key] > 1:
            errors.append("Повтор идентификатора. Все строки с ним исключены.")
        try:
            amount = parse_amount(row.raw_amount)
            if amount <= 0 and table == "orders":
                errors.append("Сумма заказа должна быть больше нуля.")
            if amount == 0 and table == "payments":
                errors.append("Нулевая операция.")
        except ValueError as error:
            amount = 0
            errors.append(str(error))
        if errors:
            issues.append(Issue(table, row, " ".join(errors)))
        else:
            yield row, amount


def reconcile(orders_file: Path, payments_file: Path) -> Report:
    raw_orders = read_table(orders_file, "orders")
    raw_payments = read_table(payments_file, "payments")
    issues: list[Issue] = []
    valid_orders = {row.key: (row, amount) for row, amount in validate_rows(raw_orders, "orders", issues)}
    excluded_orders = {issue.row.key for issue in issues}
    operations = []
    by_order = defaultdict(list)
    for row, amount in validate_rows(raw_payments, "payments", issues):
        linked = row.order_id in valid_orders
        reason = ""
        if not linked:
            if not row.order_id:
                reason = "Номер заказа не указан"
            elif row.order_id in excluded_orders:
                reason = "Заказ исключён из-за ошибки"
            else:
                reason = "Заказ не найден"
        entry = Operation(row, amount, linked, reason)
        operations.append(entry)
        if linked:
            by_order[row.order_id].append(entry)

    review_orders = {issue.row.order_id for issue in issues if issue.table == "payments"}
    orders = []
    for row, expected in valid_orders.values():
        entries = tuple(by_order[row.key])
        received = sum(op.amount for op in entries if op.amount > 0)
        refunded = -sum(op.amount for op in entries if op.amount < 0)
        orders.append(Order(row, expected, entries, row.key in review_orders, received, refunded))
    return Report(tuple(orders), tuple(operations), tuple(issues))


def spreadsheet_text(value: str) -> str:
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")) else value


def csv_data(header, rows) -> bytes:
    buffer = StringIO(newline="")
    writer = csv.writer(buffer, delimiter=";")
    writer.writerow(header)
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8-sig")


def write_report(destination: Path, report: Report) -> None:
    def decimal_amount(value: int) -> str:
        return money(value, grouping=False)

    order_rows = (
        (spreadsheet_text(order.row.key), spreadsheet_text(order.row.customer), order.row.line,
         decimal_amount(order.expected), decimal_amount(order.received), decimal_amount(order.refunded),
         decimal_amount(order.net), decimal_amount(order.balance),
         STATUSES[order.status], "Да" if order.review else "Нет")
        for order in report.orders
    )
    operation_rows = (
        (spreadsheet_text(op.row.key), spreadsheet_text(op.row.order_id), op.row.line, decimal_amount(op.amount),
         "Возврат" if op.amount < 0 else "Оплата", "Да" if op.linked else "Нет", op.reason)
        for op in report.operations
    )
    issue_rows = (
        ("Заказы" if issue.table == "orders" else "Операции", issue.row.line, spreadsheet_text(issue.row.key),
         spreadsheet_text(issue.row.order_id), spreadsheet_text(issue.row.raw_amount), issue.message)
        for issue in report.issues
    )
    tables = {
        "orders.csv": (("Заказ", "Клиент", "Строка CSV", "К оплате", "Получено", "Возвращено", "Чистыми",
                         "Остаток (+ долг, - переплата)", "Статус", "Есть исключённые операции"), order_rows),
        "payments.csv": (("Операция", "Заказ", "Строка CSV", "Сумма", "Тип", "Связана", "Почему не связана"), operation_rows),
        "issues.csv": (("Таблица", "Строка CSV", "Идентификатор", "Заказ", "Сумма из файла", "Проблема"), issue_rows),
    }
    # Stage in the destination folder, then move into place only after the archive closes.
    with NamedTemporaryFile(dir=destination.parent, prefix=".reconcile-", suffix=".tmp", delete=False) as handle:
        stage = Path(handle.name)
    try:
        with ZipFile(stage, "w", compression=ZIP_DEFLATED) as archive:
            for name, (header, rows) in tables.items():
                archive.writestr(name, csv_data(header, rows))
        if os.name == "nt":
            stage.rename(destination)
        else:
            os.link(stage, destination)
    finally:
        stage.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Сверка заказов и платежей")
    parser.add_argument("orders", type=Path, help="CSV с заказами")
    parser.add_argument("payments", type=Path, help="CSV с операциями")
    parser.add_argument("output", type=Path, help="Новый ZIP-архив для отчёта")
    args = parser.parse_args()
    try:
        report = reconcile(args.orders, args.payments)
        write_report(args.output, report)
    except (OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")
    print(f"Заказов: {len(report.orders)}. Операций: {len(report.operations)}. Ошибок: {len(report.issues)}.")
    raise SystemExit(int(bool(report.issues or any(not op.linked for op in report.operations))))


if __name__ == "__main__":
    main()
