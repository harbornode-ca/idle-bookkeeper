import pytest

from ibk.db import connect, migrate
from ibk.services import clients as service
from ibk.services.clients import NotFoundError, ValidationError
from ibk.services.t2125 import T2125_EXPENSE_ACCOUNTS


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "ibk.db")
    migrate(connection)
    try:
        yield connection
    finally:
        connection.close()


def make_client(conn, name="Acme Ltd"):
    return service.create_client(conn, name)


def test_create_client_seeds_t2125_expense_accounts(conn):
    client_id = make_client(conn)

    expense = service.list_expense_accounts(conn, client_id)

    assert len(expense) == len(T2125_EXPENSE_ACCOUNTS) == 20
    assert {e.name: e.t2125_line for e in expense} == {
        name: line for name, line in T2125_EXPENSE_ACCOUNTS
    }


def test_seed_excludes_cca_and_net_income_lines():
    lines = {line for _, line in T2125_EXPENSE_ACCOUNTS}

    assert "9936" not in lines
    assert "9369" not in lines


def test_create_client_stores_trimmed_name(conn):
    client_id = make_client(conn, "  Acme Ltd  ")

    client = service.get_client(conn, client_id)

    assert client.name == "Acme Ltd"
    assert client.archived is False


def test_client_names_are_unique_case_insensitively(conn):
    make_client(conn, "Acme Ltd")

    with pytest.raises(ValidationError, match="already exists"):
        make_client(conn, "acme ltd")


def test_blank_and_long_names_are_rejected(conn):
    with pytest.raises(ValidationError, match="is required"):
        make_client(conn, "   ")
    with pytest.raises(ValidationError, match="120 characters"):
        make_client(conn, "x" * 121)


def test_rename_client(conn):
    client_id = make_client(conn)

    service.rename_client(conn, client_id, "Acme Corp")

    assert service.get_client(conn, client_id).name == "Acme Corp"


def test_rename_client_can_keep_its_own_name(conn):
    client_id = make_client(conn)

    service.rename_client(conn, client_id, "Acme Ltd")

    assert service.get_client(conn, client_id).name == "Acme Ltd"


def test_rename_client_rejects_another_clients_name(conn):
    make_client(conn, "Acme Ltd")
    other = make_client(conn, "Other Co")

    with pytest.raises(ValidationError, match="already exists"):
        service.rename_client(conn, other, "acme ltd")


def test_account_date_format_defaults_to_auto(conn):
    client_id = make_client(conn)

    service.create_account(conn, client_id, "Chequing", "Bank", "CAD", "1234")

    assert service.list_accounts(conn, client_id)[0].date_input_format == "auto"


def test_account_date_format_is_stored_and_updated(conn):
    client_id = make_client(conn)
    account_id = service.create_account(
        conn, client_id, "Chequing", "Bank", "CAD", "1234", "DD/MM"
    )
    assert service.list_accounts(conn, client_id)[0].date_input_format == "DD/MM"

    service.update_account(conn, client_id, account_id, "Chequing", "Bank", "CAD", "1234", "MM/DD")

    assert service.list_accounts(conn, client_id)[0].date_input_format == "MM/DD"


def test_invalid_account_date_format_is_rejected(conn):
    client_id = make_client(conn)

    with pytest.raises(ValidationError, match="date input format"):
        service.create_account(conn, client_id, "Chequing", "Bank", "CAD", "1234", "YYYY")


def test_missing_client_is_not_found(conn):
    with pytest.raises(NotFoundError):
        service.get_client(conn, 999)


def test_create_account_normalizes_currency(conn):
    client_id = make_client(conn)

    account_id = service.create_account(conn, client_id, "Chequing", "Bank", " usd ", "1234")

    account = service.list_accounts(conn, client_id)[0]
    assert account.id == account_id
    assert (account.account_type, account.currency, account.last4) == ("Bank", "USD", "1234")


def test_account_currency_defaults_to_cad(conn):
    client_id = make_client(conn)

    service.create_account(conn, client_id, "Visa", "Credit", "", "8127")

    assert service.list_accounts(conn, client_id)[0].currency == "CAD"


@pytest.mark.parametrize(
    ("account_type", "currency", "last4", "message"),
    [
        ("Savings", "CAD", "1234", "Bank or Credit"),
        ("Bank", "CA", "1234", "three-letter"),
        ("Bank", "C4D", "1234", "three-letter"),
        ("Bank", "CAD", "123", "exactly four digits"),
        ("Bank", "CAD", "12a4", "exactly four digits"),
    ],
)
def test_invalid_account_fields_are_rejected(conn, account_type, currency, last4, message):
    client_id = make_client(conn)

    with pytest.raises(ValidationError, match=message):
        service.create_account(conn, client_id, "Account", account_type, currency, last4)


def test_active_account_names_are_unique_per_client(conn):
    first = make_client(conn, "First")
    second = make_client(conn, "Second")
    service.create_account(conn, first, "Chequing", "Bank", "CAD", "1111")

    with pytest.raises(ValidationError, match="already exists"):
        service.create_account(conn, first, "chequing", "Bank", "CAD", "2222")

    service.create_account(conn, second, "Chequing", "Bank", "CAD", "3333")


def test_account_operations_are_scoped_to_client(conn):
    owner = make_client(conn, "Owner")
    other = make_client(conn, "Other")
    account_id = service.create_account(conn, owner, "Chequing", "Bank", "CAD", "1111")

    with pytest.raises(NotFoundError):
        service.update_account(conn, other, account_id, "Hijack", "Bank", "CAD", "1111")
    with pytest.raises(NotFoundError):
        service.set_account_archived(conn, other, account_id, True)


def test_archive_hides_records_and_frees_the_name(conn):
    client_id = make_client(conn)
    account_id = service.create_account(conn, client_id, "Old", "Bank", "CAD", "1111")

    service.set_account_archived(conn, client_id, account_id, True)

    assert service.list_accounts(conn, client_id) == []
    assert len(service.list_accounts(conn, client_id, include_archived=True)) == 1
    service.create_account(conn, client_id, "Old", "Bank", "CAD", "2222")


def test_restore_fails_when_the_name_is_taken(conn):
    client_id = make_client(conn)
    old_id = service.create_account(conn, client_id, "Old", "Bank", "CAD", "1111")
    service.set_account_archived(conn, client_id, old_id, True)
    service.create_account(conn, client_id, "Old", "Bank", "CAD", "2222")

    with pytest.raises(ValidationError, match="already exists"):
        service.set_account_archived(conn, client_id, old_id, False)


def test_archive_and_restore_client(conn):
    client_id = make_client(conn)

    service.set_client_archived(conn, client_id, True)
    assert service.list_clients(conn) == []
    assert service.get_client(conn, client_id).archived is True

    service.set_client_archived(conn, client_id, False)
    assert [c.id for c in service.list_clients(conn)] == [client_id]


def test_expense_account_add_rename_and_archive(conn):
    client_id = make_client(conn)

    custom_id = service.create_expense_account(conn, client_id, "Subscriptions")
    service.update_expense_account(conn, client_id, custom_id, "Software subscriptions")
    service.set_expense_account_archived(conn, client_id, custom_id, True)

    archived = service.list_expense_accounts(conn, client_id, include_archived=True)
    custom = [e for e in archived if e.id == custom_id][0]
    assert custom.name == "Software subscriptions"
    assert custom.t2125_line is None
    assert custom.archived is True


def test_expense_account_name_conflicts_with_seeded_name(conn):
    client_id = make_client(conn)

    with pytest.raises(ValidationError, match="already exists"):
        service.create_expense_account(conn, client_id, "rent")
