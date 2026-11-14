document.querySelectorAll("[data-password-toggle]").forEach((toggle) => {
    const password = document.getElementById(toggle.getAttribute("aria-controls"));

    if (!password) {
        return;
    }

    toggle.addEventListener("click", () => {
        const isVisible = password.type === "text";
        password.type = isVisible ? "password" : "text";
        toggle.setAttribute("aria-pressed", String(!isVisible));
        toggle.setAttribute("aria-label", isVisible ? "Show password" : "Hide password");
    });
});
