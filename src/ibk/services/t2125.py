"""Default expense accounts seeded for each new client.

Source: CRA, "Expenses section of Form T2125", Part 4 (page dated 2026-08-31).
Excluded: CCA (line 9936), which applies to capital property rather than
day-to-day expenses, and the net income line (9369), which is a total.
"""

T2125_EXPENSE_ACCOUNTS: tuple[tuple[str, str], ...] = (
    ("Advertising", "8521"),
    ("Meals and entertainment", "8523"),
    ("Bad debts", "8590"),
    ("Insurance", "8690"),
    ("Interest and bank charges", "8710"),
    ("Business taxes, licences and memberships", "8760"),
    ("Office expenses", "8810"),
    ("Office stationery and supplies", "8811"),
    ("Professional fees", "8860"),
    ("Management and administration fees", "8871"),
    ("Rent", "8910"),
    ("Repairs and maintenance", "8960"),
    ("Salaries, wages and benefits", "9060"),
    ("Property taxes", "9180"),
    ("Travel", "9200"),
    ("Utilities", "9220"),
    ("Fuel costs (except motor vehicles)", "9224"),
    ("Delivery, freight and express", "9275"),
    ("Motor vehicle expenses", "9281"),
    ("Other expenses", "9270"),
)
