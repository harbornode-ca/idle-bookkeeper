document.querySelectorAll(".include-toggle").forEach((toggle) => {
    toggle.addEventListener("change", () => {
        const row = toggle.closest(".txn-item");
        if (!row) {
            return;
        }
        row.querySelectorAll(".txn-select").forEach((select) => {
            select.disabled = !toggle.checked;
        });
    });
});

const ADD_DIALOGS = {
    "__add_vendor__": "add-vendor-dialog",
    "__add_expense__": "add-expense-dialog",
    "__add_hst_gst__": "add-hst-gst-dialog",
    "__add_pst__": "add-pst-dialog",
};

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

document.querySelectorAll("[data-close-dialog]").forEach((button) => {
    button.addEventListener("click", () => {
        button.closest("dialog").close();
    });
});
