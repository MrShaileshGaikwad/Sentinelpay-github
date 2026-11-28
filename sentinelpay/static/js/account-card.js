document.querySelectorAll(".account-card-modern").forEach((card) => {
    const accountValue = card.querySelector("[data-account-value]");
    const toggleButton = card.querySelector("[data-account-toggle]");
    const copyButton = card.querySelector("[data-account-copy]");
    const feedback = card.querySelector("[data-account-feedback]");

    if (!accountValue || !toggleButton || !copyButton || !feedback) return;

    const accountNumber = accountValue.dataset.number;
    const maskedNumber = accountValue.dataset.mask;

    toggleButton.addEventListener("click", () => {
        const isVisible = toggleButton.getAttribute("aria-pressed") === "true";
        accountValue.textContent = isVisible ? maskedNumber : accountNumber;
        toggleButton.textContent = isVisible ? "Show" : "Hide";
        toggleButton.setAttribute("aria-pressed", String(!isVisible));
        feedback.textContent = isVisible ? "Account number masked." : "Account number visible.";
    });

    copyButton.addEventListener("click", async () => {
        const holderName = copyButton.dataset.accountHolder.trim();
        const details = [holderName, accountNumber].filter(Boolean).join(" · ");

        try {
            await navigator.clipboard.writeText(details);
            feedback.textContent = "Account details copied.";
        } catch {
            feedback.textContent = "Unable to copy account details. Check browser clipboard permissions.";
        }
    });
});
