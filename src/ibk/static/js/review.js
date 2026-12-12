const ADD_DIALOGS = {
    "__add_vendor__": "add-vendor-dialog",
    "__add_expense__": "add-expense-dialog",
    "__add_customer__": "add-customer-dialog",
    "__add_payment_method__": "add-payment-method-dialog",
    "__add_hst_gst__": "add-hst-gst-dialog",
};

function applyType(row, type) {
    row.dataset.txnType = type;
    const checkbox = row.querySelector(".txn-check");
    if (checkbox) {
        checkbox.dataset.txnType = type;
    }
    row.querySelectorAll(".txn-section").forEach((section) => {
        const active = section.dataset.sectionType === type;
        section.hidden = !active;
        section.querySelectorAll("select").forEach((select) => {
            select.disabled = !active;
        });
    });
}

document.querySelectorAll(".txn-item").forEach((row) => {
    const typeSelect = row.querySelector(".txn-type-select");
    applyType(row, typeSelect ? typeSelect.value : row.dataset.txnType);
    if (!typeSelect) {
        return;
    }
    typeSelect.addEventListener("change", () => {
        // Keep the tax choices made in the outgoing section.
        ["txn-tax-hst"].forEach((klass) => {
            const active = row.querySelector(`.txn-section:not([hidden]) .${klass}`);
            const value = active ? active.value : "";
            row.querySelectorAll(`.${klass}`).forEach((select) => {
                select.value = value;
                select.dataset.current = value.startsWith("__add_") ? "" : value;
            });
        });
        applyType(row, typeSelect.value);
        updateBulkBar();
    });
});

document.querySelectorAll(".txn-select").forEach((select) => {
    select.addEventListener("change", () => {
        if (!select.value.startsWith("__add_")) {
            return;
        }
        const dialog = document.getElementById(ADD_DIALOGS[select.value]);
        const match = select.name.match(/_(\d+)$/);
        if (dialog && match) {
            dialog.querySelector("[name='txn_id']").value = match[1];
            dialog.showModal();
            dialog.querySelector("[name='name']")?.focus();
        }
        select.value = select.dataset.current || "";
    });
});

document.querySelectorAll(".edit-glyph").forEach((button) => {
    button.addEventListener("click", () => {
        const dialog = document.getElementById(`edit-${button.dataset.editKind}-dialog`);
        if (!dialog) {
            return;
        }
        dialog.querySelector("[name='txn_id']").value = button.dataset.txnId;
        if (button.dataset.editKind === "date") {
            const [year, month] = button.dataset.date.split("-");
            dialog.querySelector("[name='year']").value = year || "";
            dialog.querySelector("[name='month']").value = month || "";
            dialog.querySelector("[name='full_date']").value = "";
        } else if (button.dataset.editKind === "amount") {
            dialog.querySelector("[name='amount']").value = button.dataset.amount;
            dialog.querySelector("[name='direction']").value = button.dataset.direction;
        } else if (button.dataset.editKind === "description") {
            dialog.querySelector("[name='description']").value = button.dataset.description;
        }
        dialog.showModal();
    });
});

const bulkBar = document.getElementById("bulk-bar");

function selectedCheckboxes() {
    return [...document.querySelectorAll(".txn-check:checked")];
}

function updateBulkBar() {
    if (!bulkBar) {
        return;
    }
    const checked = selectedCheckboxes();
    bulkBar.hidden = checked.length === 0;
    document.getElementById("bulk-count").textContent = `${checked.length} selected`;
    const types = new Set(
        checked.map((box) => box.closest(".txn-item")?.dataset.txnType || box.dataset.txnType)
    );
    bulkBar.querySelectorAll("[data-requires-type]").forEach((button) => {
        button.hidden = !(types.size === 1 && types.has(button.dataset.requiresType));
    });
    const excludeIds = document.getElementById("exclude-selected-ids");
    const excludeMode = document.getElementById("exclude-mode");
    const excludeBtn = document.getElementById("exclude-btn");
    if (excludeIds && excludeMode && excludeBtn) {
        excludeIds.value = checked.map((box) => box.dataset.txnId).join(",");
        const allExcluded =
            checked.length > 0 && checked.every((box) => box.dataset.excluded === "1");
        excludeMode.value = allExcluded ? "0" : "1";
        excludeBtn.textContent = allExcluded ? "Include Trn" : "Exclude Trn";
        excludeBtn.disabled = checked.length === 0;
    }
    document.body.classList.toggle("has-bulk-bar", checked.length > 0);
}

document.querySelectorAll(".txn-check").forEach((checkbox) => {
    checkbox.addEventListener("change", updateBulkBar);
});

if (bulkBar) {
    bulkBar.querySelectorAll("[data-bulk-dialog]").forEach((button) => {
        button.addEventListener("click", () => {
            const dialog = document.getElementById(button.dataset.bulkDialog);
            if (!dialog) {
                return;
            }
            dialog.querySelector("[name='selected_ids']").value = selectedCheckboxes()
                .map((box) => box.dataset.txnId)
                .join(",");
            dialog.showModal();
        });
    });
}

updateBulkBar();

document.querySelectorAll("[data-close-dialog]").forEach((button) => {
    button.addEventListener("click", () => {
        button.closest("dialog").close();
    });
});
