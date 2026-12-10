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
