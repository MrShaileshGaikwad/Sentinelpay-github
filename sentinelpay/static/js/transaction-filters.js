(() => {
    const form = document.getElementById("transaction-filters");
    if (!form) return;

    const dateRange = form.querySelector("#id_date_range");
    const startDate = form.querySelector("#id_start_date");
    const endDate = form.querySelector("#id_end_date");
    const customDates = form.querySelector("[data-custom-dates]");
    if (!dateRange || !startDate || !endDate || !customDates) return;

    const updateDateRange = () => {
        const isCustom = dateRange.value === "custom";
        customDates.hidden = !isCustom;
        if (isCustom) {
            startDate.required = true;
            endDate.required = true;
        } else {
            startDate.required = false;
            endDate.required = false;
        }
    };

    const updateDateLimits = () => {
        endDate.min = startDate.value;
        startDate.max = endDate.value;
    };

    dateRange.addEventListener("change", updateDateRange);
    startDate.addEventListener("change", updateDateLimits);
    endDate.addEventListener("change", updateDateLimits);
    updateDateRange();
    updateDateLimits();
})();
