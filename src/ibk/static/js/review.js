document.querySelectorAll(".include-toggle").forEach((toggle) => {
    toggle.addEventListener("change", () => {
        const row = toggle.closest("tr");
        if (!row) {
            return;
        }
        row.querySelectorAll(".txn-select").forEach((select) => {
            select.disabled = !toggle.checked;
        });
    });
});

document.querySelectorAll(".txn-select").forEach((select) => {
    select.addEventListener("change", () => {
        if (!select.value.startsWith("__add_")) {
            return;
        }
        const kind = select.value === "__add_vendor__" ? "vendor" : "expense";
        const dialog = document.getElementById(`add-${kind}-dialog`);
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
