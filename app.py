"""Tkinter workspace for exploring a reconciliation report."""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from reconcile import Issue, Operation, Order, Report, STATUSES, money, reconcile, write_report

ROOT = Path(__file__).resolve().parent
BG = "#F1F4F7"
INK = "#1C3046"
BLUE = "#1D5894"
FILTERS = {label: key for key, label in STATUSES.items()}


def table(parent, columns, height=10):
    parent.columnconfigure(0, weight=1)
    parent.rowconfigure(0, weight=1)
    names = [name for name, _, _ in columns]
    tree = ttk.Treeview(parent, columns=names, show="headings", selectmode="browse", height=height)
    for name, title, width in columns:
        tree.heading(name, text=title, anchor="w")
        tree.column(name, width=width, minwidth=min(65, width), anchor="w")
    tree.tag_configure("issue", foreground="#983921")
    tree.grid(row=0, column=0, sticky="nsew")
    vertical = ttk.Scrollbar(parent, orient="vertical", command=tree.yview)
    vertical.grid(row=0, column=1, sticky="ns")
    horizontal = ttk.Scrollbar(parent, orient="horizontal", command=tree.xview)
    horizontal.grid(row=1, column=0, sticky="ew")
    tree.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
    return tree


class ReconcileWindow:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.paths: list[Path | None] = [None, None]
        self.files = [tk.StringVar(value="Файл не выбран") for _ in self.paths]
        self.query = tk.StringVar()
        self.filter = tk.StringVar(value="Все заказы")
        self.summary = tk.StringVar(value="Выберите два CSV или откройте пример.")
        self.totals = tk.StringVar()
        self.report: Report | None = None
        self.issues_by_order: dict[str, list[Issue]] = {}
        self.busy = False
        self.result: Queue[Report | Exception] = Queue()
        self.layout()
        self.query.trace_add("write", self.show_orders)

    def layout(self) -> None:
        self.root.title("Сверка заказов и платежей")
        self.root.geometry("1120x735")
        self.root.minsize(865, 600)
        self.root.configure(bg=BG)
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=INK, font=("Segoe UI", 10))
        style.configure("Title.TLabel", font=("Segoe UI", 24, "bold"))
        style.configure("Total.TLabel", foreground=BLUE, font=("Segoe UI", 13, "bold"))
        style.configure("TButton", padding=(11, 6), font=("Segoe UI", 10))
        style.configure("Primary.TButton", background=BLUE, foreground="white")
        style.map("Primary.TButton", background=[("disabled", "#D6DEE6"), ("active", "#164477")],
                  foreground=[("disabled", "#495D72")])
        style.configure("Treeview", font=("Segoe UI", 10), rowheight=27, fieldbackground="white")
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"), padding=(7, 4))
        style.configure("TNotebook", background=BG, padding=0)
        style.configure("TNotebook.Tab", padding=(13, 6), font=("Segoe UI", 10))

        page = ttk.Frame(self.root, padding=(22, 16, 22, 12))
        page.pack(expand=True, fill="both")
        page.columnconfigure(0, weight=1)
        page.rowconfigure(5, weight=1)
        ttk.Label(page, text="Сверка заказов и платежей", style="Title.TLabel").grid(row=0, sticky="w")
        inputs = ttk.Frame(page)
        inputs.grid(row=1, sticky="ew", pady=(12, 8))
        inputs.columnconfigure(1, weight=1)
        self.input_buttons = []
        for i, caption in enumerate(("Выбрать заказы…", "Выбрать операции…")):
            button = ttk.Button(inputs, text=caption, width=21, command=lambda index=i: self.load_file(index))
            button.grid(row=i, column=0, sticky="w", pady=3)
            self.input_buttons.append(button)
            ttk.Label(inputs, textvariable=self.files[i], width=1).grid(row=i, column=1, sticky="ew", padx=10)

        actions = ttk.Frame(page)
        actions.grid(row=2, sticky="ew", pady=(0, 10))
        self.run_button = ttk.Button(actions, text="Сверить", command=self.start, style="Primary.TButton")
        self.demo_button = ttk.Button(actions, text="Открыть пример", command=self.demo)
        self.save_button = ttk.Button(actions, text="Сохранить отчёт ZIP…", command=self.save)
        self.run_button.pack(side="left")
        self.demo_button.pack(side="left", padx=8)
        self.save_button.pack(side="right")
        self.save_button.state(["disabled"])

        ttk.Label(page, textvariable=self.totals, style="Total.TLabel").grid(row=3, sticky="w")
        ttk.Label(page, textvariable=self.summary).grid(row=4, sticky="w", pady=(4, 10))
        self.tabs = ttk.Notebook(page)
        self.tabs.grid(row=5, sticky="nsew")
        self.order_tab, self.operation_tab, self.issue_tab = (ttk.Frame(self.tabs, padding=8) for _ in range(3))
        for tab, label in ((self.order_tab, "Заказы"), (self.operation_tab, "Операции"), (self.issue_tab, "Ошибки")):
            self.tabs.add(tab, text=label)

        self.order_tab.rowconfigure(1, weight=1)
        self.order_tab.columnconfigure(0, weight=1)
        filters = ttk.Frame(self.order_tab)
        filters.grid(row=0, sticky="ew", pady=(0, 7))
        ttk.Label(filters, text="Заказ или клиент").pack(side="left", padx=(0, 7))
        search = ttk.Entry(filters, textvariable=self.query, width=23)
        search.pack(side="left", padx=(0, 10))
        menu = ttk.Combobox(filters, textvariable=self.filter, state="readonly", width=24,
                            values=("Все заказы", *FILTERS, "Требуют проверки"))
        menu.pack(side="left")
        menu.bind("<<ComboboxSelected>>", self.show_orders)
        ttk.Label(filters, text="Двойной щелчок открывает заказ").pack(side="right")

        orders_body = ttk.Frame(self.order_tab)
        orders_body.grid(row=1, sticky="nsew")
        self.orders_view = table(orders_body, (
            ("id", "Заказ", 100), ("customer", "Клиент", 170), ("price", "К оплате", 110),
            ("net", "Чистыми", 110), ("balance", "Остаток", 110), ("status", "Статус", 180),
            ("review", "Проверка", 90),
        ))
        self.orders_view.bind("<Double-1>", self.detail)
        self.orders_view.bind("<Return>", self.detail)

        self.operations_view = table(self.operation_tab, (
            ("id", "Операция", 130), ("order", "Заказ", 110), ("amount", "Сумма", 110),
            ("line", "Строка CSV", 100), ("match", "Связь с заказом", 390),
        ))
        self.issues_view = table(self.issue_tab, (
            ("table", "Таблица", 95), ("line", "Строка CSV", 100), ("id", "Идентификатор", 145),
            ("order", "Заказ", 110), ("error", "Проблема", 520),
        ))

    def clear_report(self) -> None:
        self.report = None
        self.totals.set("")
        self.summary.set("Выполните сверку для выбранных файлов.")
        self.save_button.state(["disabled"])
        for view in (self.orders_view, self.operations_view, self.issues_view):
            children = view.get_children()
            if children:
                view.delete(*children)

    def load_file(self, index: int) -> None:
        path = filedialog.askopenfilename(parent=self.root, filetypes=[("CSV и TSV", "*.csv *.tsv"), ("Все файлы", "*.*")])
        if path:
            self.paths[index] = Path(path)
            self.files[index].set(path)
            self.clear_report()

    def demo(self) -> None:
        self.paths[:] = [ROOT / "examples" / "orders.csv", ROOT / "examples" / "payments.csv"]
        for variable, file in zip(self.files, self.paths):
            variable.set(f"Пример: {file.name}")
        self.start()

    def start(self) -> None:
        orders, payments = self.paths
        if self.busy:
            return
        if orders is None or payments is None:
            messagebox.showinfo("Выберите файлы", "Нужны CSV с заказами и с операциями.", parent=self.root)
            return
        self.clear_report()
        self.summary.set("Сверка выполняется…")
        self.busy = True
        for button in (*self.input_buttons, self.demo_button, self.run_button):
            button.state(["disabled"])
        Thread(target=self.calculate, args=(orders, payments), daemon=True).start()
        self.root.after(70, self.poll)

    def calculate(self, orders: Path, payments: Path) -> None:
        try:
            self.result.put(reconcile(orders, payments))
        except Exception as error:
            self.result.put(error)

    def poll(self) -> None:
        try:
            result = self.result.get_nowait()
        except Empty:
            self.root.after(70, self.poll)
            return
        self.busy = False
        for button in (*self.input_buttons, self.demo_button, self.run_button):
            button.state(["!disabled"])
        if isinstance(result, Exception):
            self.summary.set("Сверка остановлена. Проверьте входные файлы.")
            messagebox.showerror("Ошибка чтения", str(result), parent=self.root)
            return
        self.report = result
        self.render_report()

    def render_report(self) -> None:
        report = self.report
        if report is None:
            return
        grouped = defaultdict(list)
        for issue in report.issues:
            if issue.table == "payments" and issue.row.order_id:
                grouped[issue.row.order_id].append(issue)
            self.issues_view.insert("", "end", values=("Заказы" if issue.table == "orders" else "Операции",
                                                        issue.row.line, issue.row.key, issue.row.order_id, issue.message),
                                    tags=("issue",))
        self.issues_by_order = grouped
        for operation in report.operations:
            self.add_operation(self.operations_view, operation, "Привязана" if operation.linked else operation.reason)
        expected = sum(order.expected for order in report.orders)
        net = sum(order.net for order in report.orders)
        orphan = sum(not op.linked for op in report.operations)
        needs_review = sum(order.review for order in report.orders)
        stats = Counter(order.status for order in report.orders)
        self.totals.set(f"По принятым строкам: к оплате {money(expected)} ₽   ·   чистыми {money(net)} ₽")
        self.summary.set(f"Заказов: {len(report.orders)}   ·   Оплачено: {stats['paid']}   ·   Без связи: {orphan}   ·   Ошибок: {len(report.issues)}   ·   Проверить заказы: {needs_review}")
        self.tabs.tab(self.order_tab, text=f"Заказы ({len(report.orders)})")
        self.tabs.tab(self.operation_tab, text=f"Операции ({len(report.operations)})")
        self.tabs.tab(self.issue_tab, text=f"Ошибки ({len(report.issues)})")
        self.query.set("")
        self.filter.set("Все заказы")
        self.show_orders()
        self.tabs.select(self.order_tab)
        self.save_button.state(["!disabled"])

    @staticmethod
    def add_operation(view, operation: Operation, last: str) -> None:
        view.insert("", "end", values=(operation.row.key, operation.row.order_id, money(operation.amount),
                                        operation.row.line, last), tags=("issue",) if not operation.linked else ())

    def show_orders(self, *_: object) -> None:
        if self.report is None:
            return
        children = self.orders_view.get_children()
        if children:
            self.orders_view.delete(*children)
        query = self.query.get().strip().casefold()
        selected = self.filter.get()
        for index, order in enumerate(self.report.orders):
            if query not in order.row.key.casefold() and query not in order.row.customer.casefold():
                continue
            if selected == "Требуют проверки" and not order.review:
                continue
            if selected in FILTERS and order.status != FILTERS[selected]:
                continue
            self.orders_view.insert("", "end", iid=str(index), values=(
                order.row.key, order.row.customer, money(order.expected), money(order.net), money(order.balance),
                STATUSES[order.status], "Да" if order.review else "",
            ), tags=("issue",) if order.review else ())

    def detail(self, event) -> None:
        if self.report is None:
            return
        selection = self.orders_view.selection()
        row = self.orders_view.identify_row(event.y) if event.type == tk.EventType.ButtonPress else ""
        selected = row or (selection[0] if selection else "")
        if selected:
            self.show_detail(self.report.orders[int(selected)])

    def show_detail(self, order: Order) -> None:
        window = tk.Toplevel(self.root)
        window.title(f"Заказ {order.row.key}")
        window.geometry("740x450")
        window.transient(self.root)
        page = ttk.Frame(window, padding=14)
        page.pack(expand=True, fill="both")
        page.columnconfigure(0, weight=1)
        page.rowconfigure(3, weight=1)
        ttk.Label(page, text=f"{order.row.key} · {STATUSES[order.status]}", style="Total.TLabel").grid(row=0, sticky="w")
        ttk.Label(page, text=f"К оплате {money(order.expected)} ₽   ·   Получено {money(order.received)} ₽   ·   Возвращено {money(order.refunded)} ₽").grid(row=1, sticky="w", pady=8)
        ttk.Label(page, text=f"Чистыми {money(order.net)} ₽   ·   Остаток {money(order.balance)} ₽   ·   Строка заказа {order.row.line}").grid(row=2, sticky="w", pady=(0, 10))
        body = ttk.Frame(page)
        body.grid(row=3, sticky="nsew")
        view = table(body, (("id", "Операция", 105), ("order", "Заказ", 80), ("amount", "Сумма", 95),
                            ("line", "Строка CSV", 90), ("status", "Результат", 290)), height=6)
        for operation in order.operations:
            self.add_operation(view, operation, "Возврат" if operation.amount < 0 else "Оплата")
        for issue in self.issues_by_order.get(order.row.key, ()):
            view.insert("", "end", values=(issue.row.key, issue.row.order_id, issue.row.raw_amount,
                                           issue.row.line, issue.message), tags=("issue",))

    def save(self) -> None:
        if self.report is None:
            return
        path = filedialog.asksaveasfilename(parent=self.root, initialfile="reconciliation.zip", defaultextension=".zip",
                                           filetypes=[("ZIP", "*.zip")])
        if not path:
            return
        try:
            write_report(Path(path), self.report)
        except FileExistsError:
            messagebox.showerror("Имя занято", "Выберите новое имя для ZIP. Существующий файл сохранён.", parent=self.root)
        except OSError as error:
            messagebox.showerror("Не удалось записать отчёт", str(error), parent=self.root)
        else:
            messagebox.showinfo("Отчёт сохранён", path, parent=self.root)


if __name__ == "__main__":
    window = tk.Tk()
    ReconcileWindow(window)
    window.mainloop()
