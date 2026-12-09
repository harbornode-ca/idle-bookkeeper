document.querySelectorAll("[data-dropzone]").forEach((zone) => {
    const input = zone.querySelector("input[type=file]");
    const label = zone.querySelector("[data-dropzone-label]");
    const defaultText = label.textContent;

    const showSelection = () => {
        const files = Array.from(input.files);
        label.textContent = files.length
            ? `${files.length} file(s) selected: ${files.map((file) => file.name).join(", ")}`
            : defaultText;
    };

    zone.addEventListener("click", (event) => {
        if (event.target !== input) {
            input.click();
        }
    });

    ["dragenter", "dragover"].forEach((type) =>
        zone.addEventListener(type, (event) => {
            event.preventDefault();
            zone.classList.add("dragging");
        })
    );

    ["dragleave", "drop"].forEach((type) =>
        zone.addEventListener(type, (event) => {
            event.preventDefault();
            zone.classList.remove("dragging");
        })
    );

    zone.addEventListener("drop", (event) => {
        if (event.dataTransfer.files.length) {
            input.files = event.dataTransfer.files;
            showSelection();
        }
    });

    input.addEventListener("change", showSelection);
});
