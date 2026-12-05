import random
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

DB_FILE = Path(__file__).resolve().parent.parent / "data" / "sample_ecommerce.sqlite"


def main():
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    if DB_FILE.exists():
        DB_FILE.unlink()

    conn = sqlite3.connect(DB_FILE)
    cur = conn.cursor()

    cur.executescript(
        """
        CREATE TABLE users (
            user_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            city TEXT NOT NULL,
            signup_date TEXT NOT NULL
        );

        CREATE TABLE products (
            product_id INTEGER PRIMARY KEY,
            product_name TEXT NOT NULL,
            category TEXT NOT NULL,
            unit_price REAL NOT NULL
        );

        CREATE TABLE orders (
            order_id INTEGER PRIMARY KEY,
            user_id INTEGER NOT NULL,
            order_date TEXT NOT NULL,
            status TEXT NOT NULL,
            FOREIGN KEY (user_id) REFERENCES users(user_id)
        );

        CREATE TABLE order_items (
            item_id INTEGER PRIMARY KEY,
            order_id INTEGER NOT NULL,
            product_id INTEGER NOT NULL,
            quantity INTEGER NOT NULL,
            FOREIGN KEY (order_id) REFERENCES orders(order_id),
            FOREIGN KEY (product_id) REFERENCES products(product_id)
        );
        """
    )

    random.seed(42)
    cities = ["Beijing", "Shanghai", "Shenzhen", "Hangzhou", "Chengdu"]
    base_date = datetime(2025, 1, 1)

    users = [
        (i, f"User_{i:03d}", random.choice(cities), (base_date + timedelta(days=random.randint(0, 180))).strftime("%Y-%m-%d"))
        for i in range(1, 51)
    ]
    cur.executemany("INSERT INTO users VALUES (?, ?, ?, ?)", users)

    products = [
        (1, "Mechanical Keyboard", "Electronics", 89.0),
        (2, "Wireless Mouse", "Electronics", 45.0),
        (3, "4K Monitor", "Electronics", 320.0),
        (4, "Ergonomic Chair", "Furniture", 260.0),
        (5, "Standing Desk", "Furniture", 410.0),
        (6, "Noise Cancelling Headphones", "Audio", 199.0),
        (7, "USB-C Dock", "Accessories", 65.0),
        (8, "Laptop Stand", "Accessories", 35.0),
    ]
    cur.executemany("INSERT INTO products VALUES (?, ?, ?, ?)", products)

    statuses = ["completed", "completed", "completed", "cancelled", "refunded"]
    orders = []
    order_items = []
    item_id = 1
    for oid in range(1, 201):
        uid = random.randint(1, 50)
        odate = (base_date + timedelta(days=random.randint(180, 364))).strftime("%Y-%m-%d")
        status = random.choice(statuses)
        orders.append((oid, uid, odate, status))
        for _ in range(random.randint(1, 3)):
            pid = random.randint(1, 8)
            qty = random.randint(1, 4)
            order_items.append((item_id, oid, pid, qty))
            item_id += 1

    cur.executemany("INSERT INTO orders VALUES (?, ?, ?, ?)", orders)
    cur.executemany("INSERT INTO order_items VALUES (?, ?, ?, ?)", order_items)

    conn.commit()
    conn.close()
    print(f"Sample SQLite database created at: {DB_FILE}")


if __name__ == "__main__":
    main()
