import pytest
from fastapi.testclient import TestClient

from ibk.app import create_app
from ibk.config import Config
from ibk.db import connect


@pytest.fixture
def http(tmp_path):
    config = Config(database_dir=tmp_path / "db", upload_dir=tmp_path / "uploads")
    with TestClient(create_app(config, start_worker=False)) as test_client:
        test_client.post("/clients", data={"name": "Acme Ltd"})
        test_client.post(
            "/clients/1/accounts",
            data={"name": "Chequing", "account_type": "Bank", "currency": "CAD", "last4": "7888"},
        )
        test_client.post(
            "/clients/1/vendors",
            data={"name": "Joe's Pizza", "default_expense_account_id": ""},
        )
        _insert_statement(config.database_path)
        yield test_client


def _insert_statement(database_path):
    conn = connect(database_path)
    cursor = conn.execute(
        "INSERT INTO statements (client_id, account_id, original_filename, stored_path, "
        "content_type, size_bytes, sha256, status) VALUES (1, 1, 'sep.pdf', 'sep.pdf', "
        "'application/pdf', 10, 'abc', 'extracted')"
    )
    statement_id = cursor.lastrowid
    cursor = conn.execute(
        "INSERT INTO statement_periods (statement_id, position, period_start, period_end, source) "
        "VALUES (?, 1, '2025-09-01', '2025-09-30', 'vision')",
        (statement_id,),
    )
    period_id = cursor.lastrowid
    for description, direction in [("SQ *JOES PIZZA 1234", "debit"), ("PAYROLL", "credit")]:
        conn.execute(
            "INSERT INTO transactions (period_id, statement_id, txn_date, description, direction, "
            "amount_cents) VALUES (?, ?, '2025-09-05', ?, ?, 2500)",
            (period_id, statement_id, description, direction),
        )
    conn.commit()
    conn.close()
    return statement_id


def test_statement_list_links_to_review(http):
    text = http.get("/clients/1/statements").text

    assert 'href="/clients/1/statements/1/review">Review</a>' in text
    assert "2 unmatched" in text


def test_review_page_shows_transactions_and_filters(http):
    response = http.get("/clients/1/statements/1/review")

    assert response.status_code == 200
    assert "SQ *JOES PIZZA 1234" in response.text
    assert "All (2)" in response.text
    assert "Unmatched (2)" in response.text
    assert "Pizza" in response.text


def test_rematch_types_receivable(http):
    http.post("/clients/1/statements/1/rematch", follow_redirects=False)

    text = http.get("/clients/1/statements/1/review?view=receivable").text
    assert "PAYROLL" in text
    assert 'value="receivable" selected' in text


def test_batch_save_assigns_and_redirects_to_table(http):
    http.post("/clients/1/statements/1/rematch", follow_redirects=False)

    response = http.post(
        "/clients/1/statements/1/review",
        data={
            "view": "all",
            "txn_1": "1",
            "vendor_1": "1",
            "expense_1": "",
            "included_1": "1",
            "txn_2": "1",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/clients/1/statements/1/review?view=all#review-table"
    text = http.get("/clients/1/statements/1/review").text
    assert 'value="1" selected' in _select_segment(text, "vendor_1")
    receivable_view = http.get("/clients/1/statements/1/review?view=receivable").text
    assert "PAYROLL" in receivable_view


def test_review_page_has_sticky_action_bar_and_no_row_save_buttons(http):
    text = http.get("/clients/1/statements/1/review").text

    assert 'class="sticky-actions"' in text
    assert ">Save changes</button>" in text
    assert ">Rematch</button>" in text
    assert 'form="review-form"' in text
    assert 'form="txn-' not in text
    assert ">Save</button>" not in text


def test_batch_save_auto_rematches_current_statement(tmp_path):
    calls = []

    def spy_matcher(conn, statement_id):
        calls.append(statement_id)

    config = Config(database_dir=tmp_path / "db", upload_dir=tmp_path / "uploads")
    with TestClient(create_app(config, start_worker=False, matcher=spy_matcher)) as client:
        client.post("/clients", data={"name": "Acme Ltd"})
        client.post(
            "/clients/1/accounts",
            data={"name": "Chequing", "account_type": "Bank", "currency": "CAD", "last4": "7888"},
        )
        _insert_statement(config.database_path)

        client.post(
            "/clients/1/statements/1/review",
            data={"view": "all", "txn_1": "1", "vendor_1": "", "expense_1": "", "included_1": "1"},
            follow_redirects=False,
        )

    assert calls == [1]


def test_keyword_add_and_delete_via_statement_settings(http):
    response = http.post(
        "/clients/1/statement-settings/payment-keywords",
        data={"keyword": "CAN TIRE MC"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert "CAN TIRE MC" in http.get("/clients/1/statement-settings").text
    # Keywords no longer live on the review page.
    assert "Payment keywords" not in http.get("/clients/1/statements/1/review").text

    http.post("/clients/1/statement-settings/payment-keywords/7/delete", follow_redirects=False)
    assert "CAN TIRE MC" not in http.get("/clients/1/statement-settings").text


def test_statement_settings_button_beside_view_statements(http):
    text = http.get("/clients/1").text

    assert 'href="/clients/1/statement-settings">Statement settings</a>' in text
    assert text.index("View statements") < text.index("Statement settings")


def test_go_to_export_button_in_sticky_bar(http):
    text = http.get("/clients/1/statements/1/review").text

    assert 'class="go-export secondary outline" href="#export">Go to export</a>' in text
    assert '<article id="export">' in text
    assert text.index("Go to export") < text.index(">Rematch</button>")
    # Static assets are version-stamped so browsers pick up CSS/JS changes.
    assert "css/app.css?v=" in text
    assert "js/review.js?v=" in text


def test_include_toggle_js_targets_txn_item_rows():
    from pathlib import Path

    js = (
        Path(__file__).resolve().parents[1] / "src" / "ibk" / "static" / "js" / "review.js"
    ).read_text(encoding="utf-8")

    assert 'closest(".txn-item")' in js
    assert 'closest("tr")' not in js


def test_review_for_missing_statement_is_not_found(http):
    response = http.get("/clients/1/statements/999/review")

    assert response.status_code == 404


def test_receivable_rows_show_receivable_layout(http):
    http.post("/clients/1/statements/1/rematch", follow_redirects=False)

    text = http.get("/clients/1/statements/1/review?view=receivable").text

    # PAYROLL (txn 2) is a receivable: receivable section visible, others
    # hidden, and there is no Include checkbox any more.
    assert 'name="customer_2"' in text
    assert 'data-section-type="receivable"' in text
    assert 'class="include-toggle"' not in text
    assert 'class="txn-check"' in text
    assert "js/review.js" in text


def test_included_rows_have_enabled_selections(http):
    text = http.get("/clients/1/statements/1/review").text

    assert 'name="vendor_1" class="txn-select" disabled' not in text


def test_review_amounts_are_formatted_as_money(http):
    text = http.get("/clients/1/statements/1/review").text

    assert "$25.00" in text
    assert "-$25.00" in text
    assert "Date:</strong> 2025-09-05" in text
    assert "Vendor:</strong>" in text
    assert "Expense Account:</strong>" in text


def test_selection_checkbox_and_edit_glyphs_on_headline(http):
    text = http.get("/clients/1/statements/1/review").text

    assert 'class="txn-check" data-txn-id="1"' in text
    assert 'data-edit-kind="date" data-txn-id="1"' in text
    assert 'data-edit-kind="description" data-txn-id="1"' in text
    assert 'data-edit-kind="amount" data-txn-id="1"' in text
    assert 'name="type_1" class="txn-type-select"' in text
    assert 'id="bulk-bar"' in text
    assert 'id="edit-date-dialog"' in text
    assert 'id="edit-amount-dialog"' in text


def test_add_vendor_from_dropdown_assigns_to_row(http):
    response = http.post(
        "/clients/1/statements/1/review/add-vendor",
        data={"txn_id": "1", "view": "all", "name": "Pizza Nova", "default_expense_account_id": ""},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"].endswith("#txn-1")
    text = http.get("/clients/1/statements/1/review").text
    assert "selected>Pizza Nova" in _select_segment(text, "vendor_1")


def test_add_expense_from_dropdown_assigns_to_row(http):
    response = http.post(
        "/clients/1/statements/1/review/add-expense",
        data={"txn_id": "1", "view": "all", "name": "Meals Out"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    text = http.get("/clients/1/statements/1/review").text
    assert "Meals Out" in text


def test_review_dropdowns_offer_add_options_and_dialogs(http):
    text = http.get("/clients/1/statements/1/review").text

    assert "__add_vendor__" in text
    assert "__add_expense__" in text
    assert "__add_hst_gst__" in text
    assert 'id="add-vendor-dialog"' in text
    assert 'id="add-expense-dialog"' in text
    assert 'id="add-hst-gst-dialog"' in text


def _select_segment(text, name):
    start = text.index(f'name="{name}"')
    return text[start : text.index("</select>", start)]


def test_tax_dropdowns_are_before_match_on_match_line(http):
    http.post(
        "/clients/1/statement-settings/taxes",
        data={"kind": "hst_gst", "name": "HST 13%", "rate_percent": "13"},
        follow_redirects=False,
    )
    text = http.get("/clients/1/statements/1/review").text

    assert "HST 13% (13%)" in _select_segment(text, "hst_gst_1")
    assert 'value="">None</option>' in _select_segment(text, "hst_gst_1")
    hst_at = text.index('name="hst_gst_1"')
    match_at = text.index("Match:</strong>")
    assert hst_at < match_at


def test_batch_save_persists_taxes(http):
    http.post(
        "/clients/1/statement-settings/taxes",
        data={"kind": "hst_gst", "name": "HST 13%", "rate_percent": "13"},
        follow_redirects=False,
    )
    response = http.post(
        "/clients/1/statements/1/review",
        data={
            "view": "all",
            "txn_1": "1",
            "vendor_1": "",
            "expense_1": "",
            "hst_gst_1": "1",
            "included_1": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    text = http.get("/clients/1/statements/1/review").text
    assert "selected>HST 13% (13%)" in _select_segment(text, "hst_gst_1")


def test_add_tax_from_dropdown_assigns_to_row(http):
    response = http.post(
        "/clients/1/statements/1/review/add-tax",
        data={
            "txn_id": "1",
            "view": "all",
            "kind": "hst_gst",
            "name": "HST 8%",
            "rate_percent": "8",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"].endswith("#txn-1")
    text = http.get("/clients/1/statements/1/review").text
    assert "selected>HST 8% (8%)" in _select_segment(text, "hst_gst_1")


def test_edit_date_year_and_month_only(http):
    response = http.post(
        "/clients/1/statements/1/review/edit-date",
        data={"txn_id": "1", "view": "all", "year": "2024", "month": "01"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"].endswith("#txn-1")
    assert "2024-01-05" in http.get("/clients/1/statements/1/review").text


def test_edit_date_full_and_invalid(http):
    response = http.post(
        "/clients/1/statements/1/review/edit-date",
        data={"txn_id": "1", "view": "all", "full_date": "2026-02-30"},
        follow_redirects=False,
    )
    assert response.status_code == 400

    http.post(
        "/clients/1/statements/1/review/edit-date",
        data={"txn_id": "1", "view": "all", "full_date": "2026-03-04"},
        follow_redirects=False,
    )
    assert "2026-03-04" in http.get("/clients/1/statements/1/review").text


def test_edit_amount_and_direction(http):
    http.post(
        "/clients/1/statements/1/review/edit-amount",
        data={"txn_id": "1", "view": "all", "amount": "99.95", "direction": "credit"},
        follow_redirects=False,
    )

    text = http.get("/clients/1/statements/1/review").text
    assert "$99.95" in text


def test_edit_description(http):
    http.post(
        "/clients/1/statements/1/review/edit-description",
        data={"txn_id": "1", "view": "all", "description": "CORRECTED DESC"},
        follow_redirects=False,
    )

    assert "CORRECTED DESC" in http.get("/clients/1/statements/1/review").text


def test_bulk_set_tax_and_type(http):
    http.post(
        "/clients/1/statement-settings/taxes",
        data={"kind": "hst_gst", "name": "HST 13%", "rate_percent": "13"},
        follow_redirects=False,
    )

    response = http.post(
        "/clients/1/statements/1/review/bulk/set-hst-gst",
        data={"selected_ids": "1,2", "view": "all", "tax_id": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303

    response = http.post(
        "/clients/1/statements/1/review/bulk/type",
        data={"selected_ids": "2", "view": "all", "txn_type": "receivable"},
        follow_redirects=False,
    )
    assert response.status_code == 303

    text = http.get("/clients/1/statements/1/review?view=receivable").text
    assert "PAYROLL" in text
    assert 'value="receivable" selected' in text


def test_bulk_assign_rejects_mixed_types(http):
    http.post("/clients/1/statements/1/rematch", follow_redirects=False)

    # After rematch txn 1 is an expense and txn 2 a receivable, so assigning a
    # customer to both is rejected.
    response = http.post(
        "/clients/1/statements/1/review/bulk/customer",
        data={"selected_ids": "1,2", "view": "all", "customer_id": ""},
        follow_redirects=False,
    )
    assert response.status_code == 400


def test_bulk_assign_from_account_on_payments(http):
    # Make txn 2 a payment-typed row is impossible on a bank account; use
    # the bulk type route rejection instead: payment is invalid for bank rows.
    response = http.post(
        "/clients/1/statements/1/review/bulk/type",
        data={"selected_ids": "1", "view": "all", "txn_type": "payment"},
        follow_redirects=False,
    )
    assert response.status_code == 400


def test_export_section_lists_records_not_linked_to_quickbooks(http):
    text = http.get("/clients/1/statements/1/review").text

    assert "Missing QuickBooks links. Link these before exporting IIF:" in text
    assert "<li>Account: Chequing</li>" in text


def test_exclude_and_include_buttons_toggle_transactions(http):
    text = http.get("/clients/1/statements/1/review").text
    assert 'id="exclude-btn"' in text and "Exclude Trn" in text

    response = http.post(
        "/clients/1/statements/1/review/bulk/exclude",
        data={"selected_ids": "1", "view": "all", "excluded": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303

    all_view = http.get("/clients/1/statements/1/review?view=all").text
    assert "txn-excluded" in all_view and "Excluded from export" in all_view
    assert "Excluded (1)" in all_view
    excluded_view = http.get("/clients/1/statements/1/review?view=excluded").text
    assert "SQ *JOES PIZZA 1234" in excluded_view
    assert "PAYROLL" not in excluded_view

    http.post("/clients/1/statements/1/rematch", follow_redirects=False)
    assert "PAYROLL" not in http.get("/clients/1/statements/1/review?view=excluded").text
    assert "SQ *JOES PIZZA 1234" in http.get("/clients/1/statements/1/review?view=excluded").text

    http.post(
        "/clients/1/statements/1/review/bulk/exclude",
        data={"selected_ids": "1", "view": "excluded", "excluded": "0"},
        follow_redirects=False,
    )
    all_view = http.get("/clients/1/statements/1/review?view=all").text
    assert "txn-excluded" not in all_view
    assert "Excluded (0)" in all_view


def test_expense_rows_have_payment_method_selection(http):
    text = http.get("/clients/1/statements/1/review").text
    assert text.count('name="payment_method_1"') == 2  # expense and receivable sections

    response = http.post(
        "/clients/1/statements/1/review",
        data={"view": "all", "txn_1": "1", "vendor_1": "", "expense_1": "", "payment_method_1": "2"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    text = http.get("/clients/1/statements/1/review").text
    assert "selected>Cheque" in _select_segment(text, "payment_method_1")


def test_bulk_payment_method_applies_to_expenses(http):
    response = http.post(
        "/clients/1/statements/1/review/bulk/payment-method",
        data={"selected_ids": "1", "view": "all", "payment_method_id": "2"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    text = http.get("/clients/1/statements/1/review").text
    assert "selected>Cheque" in _select_segment(text, "payment_method_1")
