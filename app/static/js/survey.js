// Все ответы остаются в одной форме, в том числе при возврате на предыдущий шаг.
(() => {
    const form = document.querySelector(".survey-form");
    const progress = form.querySelector(".quiz-progress");
    const bar = progress.querySelector("progress");
    const nav = form.querySelector(".quiz-nav");
    const back = nav.querySelector("[data-back]");
    const next = nav.querySelector("[data-next]");
    const save = form.querySelector('[type="submit"]');
    const distance = form.querySelector("#long-trip");
    const steps = () => [...form.querySelectorAll(".quiz-step")];
    let active;

    // Варианты на карточке используют тот же select, что и форма без скриптов.
    function showChoices(step) {
        const select = step.querySelector(":scope > .form-field > select");
        if (!select || select.hidden) return;
        const list = document.createElement("div");
        list.className = "quiz-choices";
        list.setAttribute("role", "group");
        list.setAttribute("aria-label", select.labels[0].textContent);
        for (const option of select.options) {
            if (!option.value) continue;
            const button = document.createElement("button");
            button.type = "button";
            button.textContent = option.textContent;
            button.setAttribute("aria-pressed", option.selected);
            button.addEventListener("click", () => {
                select.value = option.selected ? "" : option.value;
                for (const item of list.children) {
                    item.setAttribute("aria-pressed", item === button && option.selected);
                }
                select.dispatchEvent(new Event("change", { bubbles: true }));
            });
            list.append(button);
        }
        select.hidden = true;
        select.after(list);
    }

    function show(step, focus = true) {
        const cards = steps();
        const index = cards.indexOf(step);
        if (index < 0) return;
        active = step;
        for (const card of cards) card.hidden = card !== step;
        showChoices(step);
        progress.querySelector("span").textContent =
            `${step.dataset.topic} · Вопрос ${index + 1} из ${cards.length}`;
        bar.max = cards.length;
        bar.value = index + 1;
        back.disabled = index === 0;
        next.hidden = index === cards.length - 1;
        save.textContent = next.hidden ? "Завершить и сохранить" : "Сохранить и выйти";
        save.classList.toggle("primary", next.hidden);
        save.classList.toggle("secondary", !next.hidden);
        if (focus) {
            step.focus({ preventScroll: true });
            progress.scrollIntoView({ block: "nearest" });
        }
    }

    back.onclick = () => show(steps()[steps().indexOf(active) - 1]);
    next.onclick = () => {
        const invalid = active.querySelector(":invalid");
        if (invalid) return invalid.reportValidity();
        const cards = steps();
        show(cards[cards.indexOf(active) + 1]);
    };
    form.addEventListener("keydown", event => {
        if (event.key === "Enter" && event.target.matches("input") && !next.hidden) {
            event.preventDefault();
            next.click();
        }
    });
    form.addEventListener("invalid", event => {
        if (event.target === form.querySelector(":invalid")) {
            show(event.target.closest(".quiz-step"));
        }
    }, true);

    // HTMX добавляет вопрос о расстоянии только для дальних поездок.
    distance.addEventListener("htmx:afterSwap", () => show(active, false));
    const trips = form.querySelector("#long_trips");
    trips.addEventListener("htmx:beforeRequest", () => { next.disabled = true; });
    trips.addEventListener("htmx:afterRequest", () => { next.disabled = false; });
    const target = document.getElementById(location.hash.slice(1));
    const problem = form.querySelector(".quiz-step .form-error");
    show((problem || target)?.closest(".quiz-step") || steps()[0], Boolean(problem || target));
    nav.hidden = progress.hidden = false;
})();
