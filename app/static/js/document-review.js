// В черновике отмечаем и необязательные поля, которые OCR мог пропустить.
const review = document.querySelector('input[name="document_draft"]')?.form;
if (review) {
    const highlight = () => {
        const counter = review.querySelector("[data-count]");
        if (counter) counter.textContent = review.querySelectorAll('[name="works"]:checked').length;
        const events = review.querySelector("[data-event-count]");
        if (events) events.textContent = review.querySelectorAll('[name="selected_events"]:checked').length;
        review.querySelectorAll('input[required], select[required], #vin, #service, [name="item_prices"]').forEach(field => {
            field.classList.toggle("review-empty", !field.value.trim());
        });
    };
    review.addEventListener("input", highlight);
    review.addEventListener("change", highlight);
    review.addEventListener("htmx:afterSwap", highlight);
    highlight();

    const list = review.querySelector(".order-items:not([data-supplies])");
    if (list) {
        const add = list.querySelector("[data-add]");
        const refresh = () => {
            const rows = list.querySelectorAll(".order-item");
            rows.forEach((row, i) => {
                row.querySelector("[data-remove]").hidden = rows.length === 1;
                row.querySelectorAll("label").forEach(label => {
                    const field = label.nextElementSibling;
                    field.id = field.id.replace(/\d+$/, String(i + 1));
                    label.htmlFor = field.id;
                    label.textContent = label.textContent.replace(/\d+/, String(i + 1));
                });
            });
            add.hidden = rows.length >= Number(list.dataset.limit);
            highlight();
            list.dispatchEvent(new Event("input", { bubbles: true }));
        };
        list.addEventListener("click", event => {
            if (event.target === add) {
                const row = list.querySelector(".order-item").cloneNode(true);
                row.querySelectorAll("input, select").forEach(field => { field.value = ""; });
                add.before(row);
                row.querySelector("input").focus();
            } else if (event.target.matches("[data-remove]")) {
                event.target.closest(".order-item").remove();
            } else {
                return;
            }
            refresh();
        });
        refresh();
    }
}

const supplies = document.querySelector("[data-supplies]");
if (supplies) {
    const form = supplies.form;
    const add = supplies.querySelector("[data-add-supply]");
    const template = supplies.querySelector("template");
    const money = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB" });
    const cents = field => Math.round(field.valueAsNumber * 100);
    // Умножаем тысячные доли количества на копейки, округляем один раз.
    const calculate = (row, initial = false) => {
        const quantity = row.querySelector('[name="material_quantities"]');
        const unit = row.querySelector('[name="material_units"]');
        const price = row.querySelector('[name="material_prices"]');
        if (!quantity.value || !unit.value || !quantity.validity.valid || !unit.validity.valid) {
            if (price.dataset.calculated) price.value = "";
            return;
        }
        const thousandths = Math.round(quantity.valueAsNumber * 1000);
        const amount = Math.round(thousandths * cents(unit) / 1000);
        // Сумма из документа может учитывать индивидуальную скидку.
        if (initial && price.value && cents(price) !== amount) return;
        price.value = (amount / 100).toFixed(2);
        price.dataset.calculated = "1";
    };
    for (const row of supplies.querySelectorAll(".supply-row")) {
        calculate(row, true);
    }
    supplies.addEventListener("input", event => {
        const field = event.target;
        if (field.name === "material_quantities" || field.name === "material_units") {
            calculate(field.closest(".supply-row"));
        } else if (field.name === "material_prices") {
            delete field.dataset.calculated;
        }
    });
    supplies.addEventListener("change", event => {
        if (event.target.name === "material_prices" && !event.target.value) {
            calculate(event.target.closest(".supply-row"));
            refresh();
        }
    });
    const refresh = () => {
        const rows = supplies.querySelectorAll(".supply-row");
        add.hidden = rows.length >= Number(supplies.dataset.limit);
        const sum = name => [...form.querySelectorAll('[name="' + name + '"]')]
            .reduce((total, field) => total + cents(field), 0);
        const works = sum("item_prices");
        const parts = sum("material_prices");
        const discount = cents(form.elements.discount) || 0;
        const total = cents(form.elements.amount);
        const net = works + parts - discount;
        const show = value => Number.isFinite(value) ? money.format(value / 100) : "нет всех цен";
        const summary = ["Работы " + show(works), "Материалы " + show(parts)];
        if (discount) summary.push("Скидка " + show(discount));
        if (Number.isFinite(net)) {
            if (net === total || !Number.isFinite(total)) summary.push("Итого " + show(net));
            else if (works + parts === total) summary.push("Скидка уже учтена в строках");
            else summary.push("Сумма по введённым строкам " + show(net));
        }
        supplies.querySelector("output").textContent = summary.join(" · ");
    };
    supplies.addEventListener("click", event => {
        if (event.target === add) {
            template.before(template.content.cloneNode(true));
            template.previousElementSibling.querySelector('[name="material_titles"]').focus();
        } else if (event.target.matches("[data-delete-supply]")) {
            event.target.closest(".supply-row").remove();
        } else return;
        refresh();
    });
    form.addEventListener("input", refresh);
    refresh();
}
