from fastmcp import FastMCP
import os
import shutil
import sqlite3
import json
import tempfile


def _is_writable_db_location(db_path: str) -> bool:
    """Return True if both the parent directory and existing DB file allow writes."""
    parent_dir = os.path.dirname(db_path)
    try:
        # SQLite requires directory write access for rollback journal/WAL files.
        with tempfile.TemporaryFile(dir=parent_dir):
            pass
        if os.path.exists(db_path):
            with open(db_path, "r+b"):
                pass
        return True
    except OSError:
        return False


def _resolve_db_path() -> str:
    """Use EXPENSES_DB_PATH if set, local expenses.db if writable, else /tmp/expenses.db."""
    env_path = os.environ.get("EXPENSES_DB_PATH")
    if env_path:
        os.makedirs(os.path.dirname(os.path.abspath(env_path)), exist_ok=True)
        return env_path

    bundled_db = os.path.join(os.path.dirname(__file__), "expenses.db")
    if _is_writable_db_location(bundled_db):
        return bundled_db

    tmp_db = os.path.join(tempfile.gettempdir(), "expenses.db")
    if not os.path.exists(tmp_db) and os.path.exists(bundled_db):
        # copyfile avoids preserving read-only permissions from container image layers.
        shutil.copyfile(bundled_db, tmp_db)
    return tmp_db


DB_PATH = _resolve_db_path()
CATEGORIES_PATH = os.path.join(os.path.dirname(__file__), "categories.json")

mcp = FastMCP("expence tracker server")


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _connect() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS expenses(
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                amount REAL NOT NULL,
                category TEXT NOT NULL,
                subcategory TEXT DEFAULT '',
                note TEXT DEFAULT ''
            )
        """)


init_db()


@mcp.tool()
def add_expense(date, amount, category, subcategory="", note=""):
    """Add a new expense entry to the database."""
    with _connect() as c:
        cur = c.execute(
            "INSERT INTO expenses(date, amount, category, subcategory, note) VALUES (?,?,?,?,?)",
            (date, amount, category, subcategory, note),
        )
        return {"status": "ok", "id": cur.lastrowid}


@mcp.tool()
def list_expenses(start_date, end_date):
    """List expense entries within an inclusive date range."""
    with _connect() as c:
        cur = c.execute(
            """
            SELECT id, date, amount, category, subcategory, note
            FROM expenses
            WHERE date BETWEEN ? AND ?
            ORDER BY id ASC
            """,
            (start_date, end_date),
        )
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


@mcp.tool()
def summarize(start_date, end_date, category=None):
    """Summarize expenses by category within an inclusive date range."""
    with _connect() as c:
        query = """
            SELECT category, SUM(amount) AS total_amount
            FROM expenses
            WHERE date BETWEEN ? AND ?
            """
        params = [start_date, end_date]

        if category:
            query += " AND category = ?"
            params.append(category)

        query += " GROUP BY category ORDER BY category ASC"

        cur = c.execute(query, params)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


@mcp.resource("expense://categories", mime_type="application/json")
def categories():
    # Read fresh each time so you can edit the file without restarting
    with open(CATEGORIES_PATH, "r", encoding="utf-8") as f:
        return f.read()


def _rows_to_dicts(cur: sqlite3.Cursor) -> list[dict]:
    return [dict(row) for row in cur.fetchall()]


def _ensure_budgets_table(conn: sqlite3.Connection) -> None:
    conn.execute("""
        CREATE TABLE IF NOT EXISTS budgets(
            category TEXT PRIMARY KEY,
            monthly_limit REAL NOT NULL
        )
    """)


@mcp.tool()
def get_expense(expense_id: int) -> dict:
    """Get a single expense entry by its ID."""
    with _connect() as c:
        row = c.execute(
            """
            SELECT id, date, amount, category, subcategory, note
            FROM expenses
            WHERE id = ?
            """,
            (expense_id,),
        ).fetchone()
        if row is None:
            return {"status": "not_found", "id": expense_id}
        return {"status": "ok", "expense": dict(row)}


@mcp.tool()
def update_expense(
    expense_id: int,
    date: str | None = None,
    amount: float | None = None,
    category: str | None = None,
    subcategory: str | None = None,
    note: str | None = None,
) -> dict:
    """Update one or more fields of an existing expense entry."""
    fields = {
        "date": date,
        "amount": amount,
        "category": category,
        "subcategory": subcategory,
        "note": note,
    }
    updates = {col: val for col, val in fields.items() if val is not None}
    if not updates:
        return {"status": "error", "message": "No fields provided to update."}

    set_clause = ", ".join(f"{col} = ?" for col in updates)
    params = [*updates.values(), expense_id]

    with _connect() as c:
        cur = c.execute(
            f"UPDATE expenses SET {set_clause} WHERE id = ?",
            params,
        )
        if cur.rowcount == 0:
            return {"status": "not_found", "id": expense_id}
        row = c.execute(
            "SELECT id, date, amount, category, subcategory, note FROM expenses WHERE id = ?",
            (expense_id,),
        ).fetchone()
        return {"status": "ok", "expense": dict(row)}


@mcp.tool()
def delete_expense(expense_id: int) -> dict:
    """Delete an expense entry by its ID."""
    with _connect() as c:
        cur = c.execute("DELETE FROM expenses WHERE id = ?", (expense_id,))
        if cur.rowcount == 0:
            return {"status": "not_found", "id": expense_id}
        return {"status": "ok", "deleted_id": expense_id}


@mcp.tool()
def search_expenses(
    query: str | None = None,
    category: str | None = None,
    subcategory: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    min_amount: float | None = None,
    max_amount: float | None = None,
    limit: int = 50,
) -> list[dict]:
    """Search and filter expense entries by keyword, category, date range, and amount."""
    clauses: list[str] = []
    params: list[object] = []

    if query:
        pattern = f"%{query}%"
        clauses.append("(note LIKE ? OR category LIKE ? OR subcategory LIKE ?)")
        params.extend([pattern, pattern, pattern])
    if category:
        clauses.append("category = ?")
        params.append(category)
    if subcategory:
        clauses.append("subcategory = ?")
        params.append(subcategory)
    if start_date:
        clauses.append("date >= ?")
        params.append(start_date)
    if end_date:
        clauses.append("date <= ?")
        params.append(end_date)
    if min_amount is not None:
        clauses.append("amount >= ?")
        params.append(min_amount)
    if max_amount is not None:
        clauses.append("amount <= ?")
        params.append(max_amount)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, min(limit, 500))
    params.append(safe_limit)

    with _connect() as c:
        cur = c.execute(
            f"""
            SELECT id, date, amount, category, subcategory, note
            FROM expenses
            {where_sql}
            ORDER BY date DESC, id DESC
            LIMIT ?
            """,
            params,
        )
        return _rows_to_dicts(cur)


@mcp.tool()
def get_spending_stats(
    start_date: str,
    end_date: str,
    category: str | None = None,
) -> dict:
    """Get aggregate spending statistics and subcategory breakdown for a date range."""
    where = "WHERE date BETWEEN ? AND ?"
    params: list[object] = [start_date, end_date]
    if category:
        where += " AND category = ?"
        params.append(category)

    with _connect() as c:
        summary_row = c.execute(
            f"""
            SELECT
                COUNT(*) AS expense_count,
                COALESCE(SUM(amount), 0.0) AS total_amount,
                COALESCE(AVG(amount), 0.0) AS average_amount,
                COALESCE(MIN(amount), 0.0) AS min_amount,
                COALESCE(MAX(amount), 0.0) AS max_amount
            FROM expenses
            {where}
            """,
            params,
        ).fetchone()
        sub_cur = c.execute(
            f"""
            SELECT
                category,
                subcategory,
                COUNT(*) AS expense_count,
                SUM(amount) AS total_amount
            FROM expenses
            {where}
            GROUP BY category, subcategory
            ORDER BY total_amount DESC
            """,
            params,
        )
        stats = dict(summary_row)
        stats["average_amount"] = round(stats["average_amount"], 2)
        stats["total_amount"] = round(stats["total_amount"], 2)
        stats["by_subcategory"] = _rows_to_dicts(sub_cur)
        return stats


@mcp.tool()
def monthly_summary(
    year: int | None = None,
    category: str | None = None,
) -> list[dict]:
    """Summarize total spending and transaction count grouped by month (YYYY-MM)."""
    clauses: list[str] = []
    params: list[object] = []

    if year is not None:
        clauses.append("substr(date, 1, 4) = ?")
        params.append(f"{year:04d}")
    if category:
        clauses.append("category = ?")
        params.append(category)

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

    with _connect() as c:
        cur = c.execute(
            f"""
            SELECT
                substr(date, 1, 7) AS month,
                COUNT(*) AS expense_count,
                ROUND(SUM(amount), 2) AS total_amount
            FROM expenses
            {where_sql}
            GROUP BY month
            ORDER BY month ASC
            """,
            params,
        )
        return _rows_to_dicts(cur)


@mcp.tool()
def top_expenses(
    start_date: str,
    end_date: str,
    limit: int = 10,
    category: str | None = None,
) -> list[dict]:
    """Return the highest-amount expenses within an inclusive date range."""
    where = "WHERE date BETWEEN ? AND ?"
    params: list[object] = [start_date, end_date]
    if category:
        where += " AND category = ?"
        params.append(category)

    safe_limit = max(1, min(limit, 100))
    params.append(safe_limit)

    with _connect() as c:
        cur = c.execute(
            f"""
            SELECT id, date, amount, category, subcategory, note
            FROM expenses
            {where}
            ORDER BY amount DESC, date DESC
            LIMIT ?
            """,
            params,
        )
        return _rows_to_dicts(cur)


@mcp.tool()
def list_categories(category: str | None = None) -> dict:
    """List available expense categories and subcategories from categories.json."""

    with open(CATEGORIES_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    if category is None:
        return data
    if category not in data:
        return {
            "status": "not_found",
            "category": category,
            "available_categories": list(data.keys()),
        }
    return {category: data[category]}


@mcp.tool()
def set_budget(category: str, monthly_limit: float) -> dict:
    """Set or update the monthly spending limit for a category."""
    if monthly_limit < 0:
        return {"status": "error", "message": "monthly_limit must be non-negative."}

    with _connect() as c:
        _ensure_budgets_table(c)
        c.execute(
            """
            INSERT INTO budgets(category, monthly_limit)
            VALUES (?, ?)
            ON CONFLICT(category) DO UPDATE SET monthly_limit = excluded.monthly_limit
            """,
            (category, monthly_limit),
        )
    return {"status": "ok", "category": category, "monthly_limit": monthly_limit}


@mcp.tool()
def get_budget_status(month: str, category: str | None = None) -> list[dict]:
    """Compare actual spending in a month (YYYY-MM) against configured category budgets."""
    if (
        len(month) != 7
        or month[4] != "-"
        or not (month[:4].isdigit() and month[5:].isdigit())
    ):
        return [{"status": "error", "message": "month must be in YYYY-MM format."}]

    params: list[object] = [month]
    where_sql = ""
    if category:
        where_sql = "WHERE b.category = ?"
        params.append(category)

    with _connect() as c:
        _ensure_budgets_table(c)
        cur = c.execute(
            f"""
            SELECT
                b.category AS category,
                b.monthly_limit AS monthly_limit,
                COALESCE(SUM(e.amount), 0.0) AS spent
            FROM budgets b
            LEFT JOIN expenses e
                ON e.category = b.category AND substr(e.date, 1, 7) = ?
            {where_sql}
            GROUP BY b.category, b.monthly_limit
            ORDER BY b.category ASC
            """,
            params,
        )
        results = []
        for row in cur.fetchall():
            limit_val = row["monthly_limit"]
            spent_val = round(row["spent"], 2)
            remaining = round(limit_val - spent_val, 2)
            percent_used = (
                round((spent_val / limit_val) * 100, 2) if limit_val > 0 else None
            )
            results.append(
                {
                    "category": row["category"],
                    "month": month,
                    "monthly_limit": limit_val,
                    "spent": spent_val,
                    "remaining": remaining,
                    "percent_used": percent_used,
                    "over_budget": spent_val > limit_val,
                }
            )
        return results


@mcp.tool()
def delete_budget(category: str) -> dict:
    """Remove the monthly spending budget for a category."""
    with _connect() as c:
        _ensure_budgets_table(c)
        cur = c.execute("DELETE FROM budgets WHERE category = ?", (category,))
        if cur.rowcount == 0:
            return {"status": "not_found", "category": category}
        return {"status": "ok", "deleted_category": category}


def main() -> None:
    """Run the FastMCP expense tracker server over HTTP."""
    mcp.run(transport="http", host="0.0.0.0", port=8000)


if __name__ == "__main__":
    main()
