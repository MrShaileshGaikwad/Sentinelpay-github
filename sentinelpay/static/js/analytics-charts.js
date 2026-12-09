(() => {
    const svgNamespace = "http://www.w3.org/2000/svg";
    const dataElement = document.getElementById("customer-analytics-data");
    const points = dataElement ? JSON.parse(dataElement.textContent) : [];

    const makeSvgElement = (name, attributes, text) => {
        const element = document.createElementNS(svgNamespace, name);
        Object.entries(attributes || {}).forEach(([key, value]) => {
            element.setAttribute(key, value);
        });
        if (text !== undefined) element.textContent = text;
        return element;
    };

    const showPointDetails = (point, detail) => {
        const lines = [
            `${point.label} · ${point.date}`,
            `Transactions: ${point.total}`,
            `Total value: ₹${Number(point.amount).toLocaleString("en-IN")}`,
            `Successful: ${point.succeeded} · Failed/rejected: ${point.failed}`,
            `Flagged: ${point.flagged} · Under review: ${point.under_review}`,
            `Average risk score: ${point.average_risk === null ? "Not assessed" : `${point.average_risk}/100`}`,
            `Risk bands (assessed): Low ${point.low_risk}, Medium ${point.medium_risk}, High ${point.high_risk}, Critical ${point.critical_risk}`
        ];
        detail.textContent = lines.join("\n");
    };

    document.querySelectorAll("[data-analytics-line-chart]").forEach((svg) => {
        if (!points.length) return;
        const width = 760;
        const height = 280;
        const left = 46;
        const right = 18;
        const top = 18;
        const bottom = 44;
        const plotWidth = width - left - right;
        const plotHeight = height - top - bottom;
        const detail = document.querySelector("[data-activity-detail]");
        const secondaryKey = svg.dataset.secondSeries || "flagged";
        const values = points.flatMap((point) => [
            Number(point.total) || 0,
            Number(point[secondaryKey]) || 0
        ]);
        const maxValue = Math.max(1, ...values);
        const tick = Math.max(1, Math.ceil(maxValue / 4));
        const scaleMax = Math.ceil(maxValue / tick) * tick;
        const xFor = (index) => left + (points.length <= 1 ? plotWidth / 2 : index * plotWidth / (points.length - 1));
        const yFor = (value) => top + plotHeight - (value / scaleMax) * plotHeight;

        for (let value = 0; value <= scaleMax; value += tick) {
            const y = yFor(value);
            svg.appendChild(makeSvgElement("line", {
                x1: left, y1: y, x2: width - right, y2: y, class: "analytics-grid-line"
            }));
            svg.appendChild(makeSvgElement("text", {
                x: left - 9, y: y + 4, "text-anchor": "end", class: "analytics-axis-label"
            }, String(value)));
        }

        svg.appendChild(makeSvgElement("line", {
            x1: left, y1: top, x2: left, y2: top + plotHeight, class: "analytics-axis-line"
        }));
        svg.appendChild(makeSvgElement("line", {
            x1: left, y1: top + plotHeight, x2: width - right, y2: top + plotHeight, class: "analytics-axis-line"
        }));

        const labelStep = Math.max(1, Math.ceil((points.length - 1) / 6));
        points.forEach((point, index) => {
            if (index % labelStep !== 0 && index !== points.length - 1) return;
            svg.appendChild(makeSvgElement("text", {
                x: xFor(index), y: height - 12, "text-anchor": "middle", class: "analytics-axis-label"
            }, point.label));
        });

        const series = [
            { key: "total", color: "#2563eb", className: "volume-series" },
            { key: secondaryKey, color: "#059669", className: "flagged-series" }
        ];
        series.forEach(({ key, color, className }) => {
            const plotted = points.map((point, index) => ({
                x: xFor(index),
                y: yFor(Number(point[key]) || 0),
                value: Number(point[key]) || 0,
                point
            }));
            if (plotted.length > 1) {
                let path = `M ${plotted[0].x} ${plotted[0].y}`;
                for (let index = 1; index < plotted.length; index += 1) {
                    const previous = plotted[index - 1];
                    const current = plotted[index];
                    const midpoint = (previous.x + current.x) / 2;
                    path += ` C ${midpoint} ${previous.y}, ${midpoint} ${current.y}, ${current.x} ${current.y}`;
                }
                svg.appendChild(makeSvgElement("path", {
                    d: path, class: `analytics-line ${className}`, stroke: color
                }));
            }
            plotted.forEach((item) => {
                const marker = makeSvgElement("circle", {
                    cx: item.x,
                    cy: item.y,
                    r: points.length > 35 ? 2.5 : 4,
                    fill: color,
                    class: `analytics-point ${className}`,
                    tabindex: "0",
                    role: "button",
                    "aria-label": `${item.point.label}: ${item.value} ${key === "total" ? "transactions" : "flagged or reviewed"}`
                });
                const tooltip = [
                    `${item.point.label}: ${item.value} ${key === "total" ? "transactions" : "flagged or reviewed"}`,
                    `Total value ₹${Number(item.point.amount).toLocaleString("en-IN")}`,
                    `Successful ${item.point.succeeded}; failed ${item.point.failed}`,
                    `Flagged ${item.point.flagged}; under review ${item.point.under_review}`,
                    `Average risk ${item.point.average_risk === null ? "not assessed" : `${item.point.average_risk}/100`}`
                ].join(" · ");
                marker.appendChild(makeSvgElement("title", {}, tooltip));
                marker.addEventListener("click", () => showPointDetails(item.point, detail));
                marker.addEventListener("keydown", (event) => {
                    if (event.key === "Enter" || event.key === " ") {
                        event.preventDefault();
                        showPointDetails(item.point, detail);
                    }
                });
                svg.appendChild(marker);
            });
        });
    });

    const distributionElement = document.getElementById("risk-distribution-data");
    const distribution = distributionElement
        ? JSON.parse(distributionElement.textContent)
        : [];
    const riskColors = {
        LOW: "#10b981",
        MEDIUM: "#f59e0b",
        HIGH: "#ef4444",
        CRITICAL: "#991b1b"
    };
    const polarPoint = (angle, radius) => {
        const radians = (angle - 90) * Math.PI / 180;
        return {
            x: 120 + radius * Math.cos(radians),
            y: 120 + radius * Math.sin(radians)
        };
    };
    document.querySelectorAll("[data-risk-pie-chart]").forEach((svg) => {
        const container = svg.closest(".risk-pie-layout");
        const summary = container.querySelector("[data-risk-pie-summary]");
        const legendItems = Array.from(container.querySelectorAll("[data-risk-key]"));
        const total = distribution.reduce((sum, item) => sum + Number(item.count || 0), 0);
        const resetSummary = () => {
            summary.textContent = `${total} assessed payment${total === 1 ? "" : "s"}`;
        };

        if (!total) {
            svg.appendChild(makeSvgElement("circle", {
                cx: "120", cy: "120", r: "108", fill: "#e8edf3"
            }));
            return;
        }

        let angle = 0;
        distribution.forEach((item) => {
            const count = Number(item.count || 0);
            if (!count) return;
            const endAngle = angle + count / total * 360;
            const fullCircle = endAngle - angle >= 359.999;
            const sector = makeSvgElement(fullCircle ? "circle" : "path", {
                class: "risk-pie-sector",
                fill: riskColors[item.key] || "#64748b",
                tabindex: "0",
                role: "button",
                "aria-label": `${item.label}: ${count} of ${total} payments, ${item.width}%`
            });
            if (fullCircle) {
                sector.setAttribute("cx", "120");
                sector.setAttribute("cy", "120");
                sector.setAttribute("r", "108");
            } else {
                const start = polarPoint(angle, 108);
                const end = polarPoint(endAngle, 108);
                const largeArc = endAngle - angle > 180 ? 1 : 0;
                sector.setAttribute(
                    "d",
                    `M 120 120 L ${start.x} ${start.y} A 108 108 0 ${largeArc} 1 ${end.x} ${end.y} Z`
                );
            }
            sector.appendChild(makeSvgElement(
                "title",
                {},
                `${item.label}: ${count} (${item.width}%)`
            ));

            const showCategory = () => {
                summary.textContent = `${item.label}: ${count} of ${total} payments (${item.width}%)`;
                const matchingItem = legendItems.find(
                    (legendItem) => legendItem.dataset.riskKey === item.key
                );
                if (matchingItem) matchingItem.classList.add("is-hovered");
            };
            const clearCategory = () => {
                resetSummary();
                legendItems.forEach((legendItem) => legendItem.classList.remove("is-hovered"));
            };
            sector.addEventListener("mouseenter", showCategory);
            sector.addEventListener("mouseleave", clearCategory);
            sector.addEventListener("focus", showCategory);
            sector.addEventListener("blur", clearCategory);
            sector.addEventListener("click", () => {
                const matchingItem = legendItems.find(
                    (legendItem) => legendItem.dataset.riskKey === item.key
                );
                if (matchingItem) matchingItem.click();
            });
            sector.addEventListener("keydown", (event) => {
                if (event.key === "Enter" || event.key === " ") {
                    event.preventDefault();
                    sector.click();
                }
            });

            svg.appendChild(sector);
            angle = endAngle;
        });
        resetSummary();
    });

    const periodForm = document.querySelector(".analytics-period-form");
    if (periodForm) {
        const periodSelect = periodForm.querySelector('select[name="period"]');
        const dateFields = periodForm.querySelectorAll(".period-date-field");
        const updateDateFields = () => {
            dateFields.forEach((field) => {
                field.hidden = periodSelect.value !== "custom";
            });
        };
        periodSelect.addEventListener("change", updateDateFields);
        updateDateFields();
    }

    const riskRows = Array.from(document.querySelectorAll("[data-risk-row]"));
    const riskFilters = Array.from(document.querySelectorAll("[data-risk-filter]"));
    const filterLabel = document.querySelector("[data-risk-filter-label]");
    const applyRiskFilter = (category) => {
        let visibleCount = 0;
        riskRows.forEach((row) => {
            const visible = category === "ALL" || row.dataset.riskRow === category;
            row.hidden = !visible;
            if (visible) visibleCount += 1;
        });
        riskFilters.forEach((button) => {
            const active = button.dataset.riskFilter === category;
            button.classList.toggle("is-selected", active);
            button.setAttribute("aria-pressed", String(active));
        });
        if (filterLabel) {
            filterLabel.textContent = category === "ALL"
                ? `Showing up to 100 assessed payments from the selected period (${visibleCount} shown).`
                : `${category} risk transactions · ${visibleCount} shown.`;
        }
    };
    riskFilters.forEach((button) => {
        button.addEventListener("click", () => applyRiskFilter(button.dataset.riskFilter));
    });
    if (riskFilters.length) {
        const requestedCategory = new URLSearchParams(window.location.search).get("category");
        applyRiskFilter(riskFilters.some((button) => button.dataset.riskFilter === requestedCategory)
            ? requestedCategory
            : "ALL");
    }

    document.querySelectorAll("[data-print-report]").forEach((button) => {
        button.addEventListener("click", () => window.print());
    });
})();
