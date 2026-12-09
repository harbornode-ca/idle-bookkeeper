import pytest

from ibk.db import connect, migrate
from ibk.services import clients as clients_service
from ibk.services import vendors as service
from ibk.services.clients import NotFoundError, ValidationError


@pytest.fixture
def conn(tmp_path):
    connection = connect(tmp_path / "ibk.db")
    migrate(connection)
    try:
        yield connection
    finally:
        connection.close()


def expense_id(conn, client_id, name):
    return next(
        e.id
        for e in clients_service.list_expense_accounts(conn, client_id, include_archived=True)
        if e.name == name
    )


@pytest.fixture
def client_id(conn):
    return clients_service.create_client(conn, "Acme Ltd")


def test_create_vendor_with_default_expense_account(conn, client_id):
    rent = expense_id(conn, client_id, "Rent")

    vendor_id = service.create_vendor(conn, client_id, "  Landlord Co ", rent)

    vendor = service.get_vendor(conn, client_id, vendor_id)
    assert vendor.name == "Landlord Co"
    assert vendor.default_expense_account_id == rent
    assert vendor.default_expense_account_name == "Rent"


def test_vendor_without_default_expense_account(conn, client_id):
    vendor_id = service.create_vendor(conn, client_id, "Corner Store")

    assert service.get_vendor(conn, client_id, vendor_id).default_expense_account_name is None


def test_vendor_names_are_unique_per_client_case_insensitively(conn, client_id):
    service.create_vendor(conn, client_id, "Joe's Pizza")

    with pytest.raises(ValidationError, match="already exists"):
        service.create_vendor(conn, client_id, "JOE'S PIZZA")


def test_blank_vendor_name_is_rejected(conn, client_id):
    with pytest.raises(ValidationError, match="Vendor name is required"):
        service.create_vendor(conn, client_id, "  ")


def test_default_expense_account_must_belong_to_client(conn, client_id):
    other = clients_service.create_client(conn, "Other Co")
    foreign = expense_id(conn, other, "Rent")

    with pytest.raises(ValidationError, match="active expense account"):
        service.create_vendor(conn, client_id, "Landlord", foreign)


def test_archived_default_expense_account_is_rejected_for_new_choice(conn, client_id):
    rent = expense_id(conn, client_id, "Rent")
    clients_service.set_expense_account_archived(conn, client_id, rent, True)

    with pytest.raises(ValidationError, match="active expense account"):
        service.create_vendor(conn, client_id, "Landlord", rent)


def test_unchanged_archived_default_is_kept_on_edit(conn, client_id):
    rent = expense_id(conn, client_id, "Rent")
    vendor_id = service.create_vendor(conn, client_id, "Landlord", rent)
    clients_service.set_expense_account_archived(conn, client_id, rent, True)

    service.update_vendor(conn, client_id, vendor_id, "Landlord Co", rent)

    assert service.get_vendor(conn, client_id, vendor_id).default_expense_account_id == rent


def test_update_vendor_changes_name_and_default(conn, client_id):
    vendor_id = service.create_vendor(conn, client_id, "Landlord")
    utilities = expense_id(conn, client_id, "Utilities")

    service.update_vendor(conn, client_id, vendor_id, "Hydro Co", utilities)

    vendor = service.get_vendor(conn, client_id, vendor_id)
    assert (vendor.name, vendor.default_expense_account_name) == ("Hydro Co", "Utilities")


def test_update_vendor_can_clear_default(conn, client_id):
    rent = expense_id(conn, client_id, "Rent")
    vendor_id = service.create_vendor(conn, client_id, "Landlord", rent)

    service.update_vendor(conn, client_id, vendor_id, "Landlord", None)

    assert service.get_vendor(conn, client_id, vendor_id).default_expense_account_id is None


def test_archive_hides_vendor_and_restore_checks_name(conn, client_id):
    vendor_id = service.create_vendor(conn, client_id, "Old Name")
    service.set_vendor_archived(conn, client_id, vendor_id, True)
    assert service.list_vendors(conn, client_id) == []

    service.create_vendor(conn, client_id, "Old Name")

    with pytest.raises(ValidationError, match="already exists"):
        service.set_vendor_archived(conn, client_id, vendor_id, False)


def test_vendor_operations_are_scoped_to_client(conn, client_id):
    other = clients_service.create_client(conn, "Other Co")
    vendor_id = service.create_vendor(conn, client_id, "Landlord")

    with pytest.raises(NotFoundError):
        service.get_vendor(conn, other, vendor_id)
    with pytest.raises(NotFoundError):
        service.update_vendor(conn, other, vendor_id, "Hijack", None)


def test_add_alias_normalizes_and_lists(conn, client_id):
    vendor_id = service.create_vendor(conn, client_id, "Joe's Pizza")

    service.add_alias(conn, client_id, vendor_id, "  sq *joes   pizza ")

    aliases = service.list_aliases(conn, client_id, vendor_id)
    assert [a.alias for a in aliases] == ["SQ *JOES PIZZA"]


def test_alias_belongs_to_one_vendor_per_client(conn, client_id):
    first = service.create_vendor(conn, client_id, "First")
    second = service.create_vendor(conn, client_id, "Second")
    service.add_alias(conn, client_id, first, "AMZN MKTP")

    with pytest.raises(ValidationError, match="already used by vendor 'First'"):
        service.add_alias(conn, client_id, second, "amzn  mktp")


def test_alias_can_repeat_across_clients(conn, client_id):
    other = clients_service.create_client(conn, "Other Co")
    first = service.create_vendor(conn, client_id, "First")
    second = service.create_vendor(conn, other, "Second")

    service.add_alias(conn, client_id, first, "AMZN MKTP")
    service.add_alias(conn, other, second, "AMZN MKTP")


def test_blank_and_long_aliases_are_rejected(conn, client_id):
    vendor_id = service.create_vendor(conn, client_id, "Vendor")

    with pytest.raises(ValidationError, match="Alias is required"):
        service.add_alias(conn, client_id, vendor_id, "   ")
    with pytest.raises(ValidationError, match="100 characters"):
        service.add_alias(conn, client_id, vendor_id, "x" * 101)


def test_remove_alias(conn, client_id):
    vendor_id = service.create_vendor(conn, client_id, "Vendor")
    alias_id = service.add_alias(conn, client_id, vendor_id, "SHELL 1234")

    service.remove_alias(conn, client_id, vendor_id, alias_id)

    assert service.list_aliases(conn, client_id, vendor_id) == []
    with pytest.raises(NotFoundError):
        service.remove_alias(conn, client_id, vendor_id, alias_id)
