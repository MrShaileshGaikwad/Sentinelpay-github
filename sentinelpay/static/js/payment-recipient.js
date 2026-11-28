(() => {
    const form = document.querySelector(".payment-page form");
    if (!form) return;

    const methodInputs = form.querySelectorAll('input[name="recipient_method"]');
    const panels = form.querySelectorAll("[data-recipient-panel]");
    if (!methodInputs.length || !panels.length) return;

    const updatePanels = () => {
        const selected = form.querySelector('input[name="recipient_method"]:checked');
        const selectedMethod = selected ? selected.value : "";
        panels.forEach((panel) => {
            const active = panel.dataset.recipientPanel === selectedMethod;
            panel.hidden = !active;
            panel.querySelectorAll("input, select, textarea").forEach((input) => {
                input.disabled = !active;
            });
        });
    };

    methodInputs.forEach((input) => input.addEventListener("change", updatePanels));
    updatePanels();

    const beneficiarySearch = form.querySelector("[data-beneficiary-search]");
    const beneficiarySelect = form.querySelector("[data-beneficiary-select]");
    if (beneficiarySearch && beneficiarySelect) {
        beneficiarySearch.addEventListener("input", () => {
            const query = beneficiarySearch.value.trim().toLocaleLowerCase();
            Array.from(beneficiarySelect.options).forEach((option) => {
                option.hidden = Boolean(query) && !option.selected &&
                    !option.textContent.toLocaleLowerCase().includes(query);
            });
        });
    }
})();
