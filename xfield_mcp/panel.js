"use strict";
const el = id => document.getElementById(id);
const previewRefs = el("preview-refs");
const storageKey = "xfield.manual.tab";
const fragment = location.hash;
if (fragment) history.replaceState(null, "", location.pathname);
let opening = /^#open=([A-Za-z0-9_-]{43})$/.exec(fragment)?.[1];
let tabState = {}, storageOK = true;
try {
    if (fragment) sessionStorage.removeItem(storageKey);
    else tabState = JSON.parse(sessionStorage.getItem(storageKey)) ?? {};
} catch { storageOK = false; }
let authorized = false, terminalConnection = false, retryTimer, retryDelay = 1200;
const fields = {enabled:"Новые отправки", paused:"Пауза отправок", daily:"Суточный предел",
    create:"Создание изображения", edit:"Правка изображения", video:"Создание видео", slots:"Параллельные задания",
    currency:"Валюта", wait:"Длительность цикла проверки статуса, с"};
const fieldHelp = {enabled:"Когда выключено, новые запросы не отправляются.", paused:"Пауза блокирует новые отправки и не прерывает уже отправленные задания.",
    slots:"Задачи с неизвестным исходом отправки тоже занимают место до сверки."};
const inputs = {}, sliders = {}, fills = {}, errors = {};
const moneyScale = {daily:5000, create:500, edit:500, video:2000}; // Minimum slider ranges in hundredths.
const maxMoney = 999999999999;
let draftBase, draftChanges, settingsUncertain, settingsProblem;
let socket, pending, pendingPlan, queued, revision, policy, policyAction, available;
let priorityRevoke, revokeSerial = 0, refreshAfterRevoke;
let catalogTimer, deferredCatalog, priceTimer;
let selected = tabState.selected, snapshot, expiryTimer, items = new Map(), listing, summaryKey, selectedDetails;
const reviewedPlans = new Map(); // Display metadata only; decisions still require the live snapshot.
const reads = new Set(["view", "review", "preview", "catalog", "catalog_status"]);
const obsolete = new Set(["POLICY_CHANGED", "STALE_PLAN", "PLAN_EXPIRED"]);
const budgetChecks = new Set(Array.isArray(tabState.budgetChecks) ? tabState.budgetChecks : []);
const fd = window.FineDesign;
let selectionVersion = 0, pendingVersion, previewKey, previewCheck, previewDecodeFailed;
const narrow = matchMedia("(max-width: 1000px)");
const at = seconds => new Date(seconds * 1000).toLocaleString("ru-RU");
const decimal = value => String(value).replace(".", ",");
const money = units => decimal((units / 100).toFixed(2));
const amount = data => `${decimal(data.amount)}\u00a0${data.currency}`;
const settingsWriting = () => pending === "save_policy" || queued?.[0].type === "save_policy";
const writes = {decide:"Решение не отправлено.", revoke:"Отзыв не отправлен.", save_policy:"Лимиты не отправлены."};
const outcomes = {CONFIRMED:"Разрешено один раз. Только исходная сессия может вызвать submit.",
    REJECTED:"План отклонён.", REVOKED:"Согласие отозвано.", POLICY_SAVED:"Лимиты сохранены.",
    ALREADY_DECIDED:"Решение уже принято. Проверьте очередь. Отзыв выполняется отдельно.",
    STALE_ACTION:"Действие устарело. Проверьте текущее состояние.",
    POLICY_CONFLICT:"Другое окно сохранило лимиты. Закройте и откройте окно, чтобы сверить текущие значения.",
    INVALID_POLICY:"Не удалось сохранить лимиты. Проверьте суммы, валюту, параллельность и длительность цикла.",
    POLICY_CHANGED:"Лимиты изменились. Проверьте текущую версию и обновите план.",
    STALE_PLAN:"План устарел. Проверьте действующее задание.", PLAN_EXPIRED:"Срок плана истёк."};
const terminal = new Set(["COMPLETED", "CANCELLED", "FAILED", "CHECK_INPUT", "CHECK_ACCESS", "CHECK_BALANCE",
    "PLAN_EXPIRED", "POLICY_CHANGED", "NOT_SENT"]);
const states = {
    CONSENT_REQUIRED:["К подтверждению", "warn"], CONFIRMED:["Разрешено один раз", "info"],
    WAITING_SLOT:["Нет свободного слота", "warn"], WAITING_BUDGET:["Недостаточно лимита", "warn"],
    ACCEPTED:["Принято", "info"], SUBMITTING:["Отправляется", "info"], IN_QUEUE:["У провайдера в очереди", "info"],
    IN_PROGRESS:["В работе", "info"], COMPLETED:["Выполнено", "ok"], CANCELLED:["Отменено", "info"],
    FAILED:["Ошибка обработки", "error"], UNKNOWN_SUBMISSION:["Исход отправки неизвестен", "error"],
    CHECK_INPUT:["Проверьте параметры", "error"], CHECK_ACCESS:["Проверьте доступ", "error"],
    CHECK_BALANCE:["Проверьте баланс", "error"], PLAN_EXPIRED:["Срок плана истёк", "warn"],
    POLICY_CHANGED:["Лимиты изменились", "warn"], NOT_SENT:["Не отправлено", "info"],
    BUDGET_LIMIT:["Недостаточно лимита", "warn"], REVIEW_REQUIRED:["Проверьте снова", "warn"],
    PAUSED:["Пауза", "warn"], PAYMENT_DISABLED:["Отправки выключены", "warn"], STALE_PLAN:["План устарел", "warn"]
};
const operations = {"image.generate":"Создание изображения", "image.edit":"Редактирование изображения", "video.generate":"Создание видео"};

for (const [name, title] of Object.entries(fields)) {
    const row = node("div", "setting"), label = node("label", "", title);
    const moneyField = Object.hasOwn(moneyScale, name), toggle = name === "enabled" || name === "paused";
    const input = node(name === "slots" ? "select" : "input");
    if (name === "slots") for (let value = 0; value <= 4; value++) input.add(new Option(value || "0 · Отключено", value));
    else input.type = toggle ? "checkbox" : "text";
    if (name === "currency") { input.maxLength = 3; input.spellcheck = false; }
    if (moneyField || name === "wait") input.inputMode = moneyField ? "decimal" : "numeric";
    if (toggle) { input.setAttribute("role", "switch"); row.classList.add("setting-switch"); }
    if (moneyField) row.classList.add("setting-money");
    input.id = `setting-${name}`; label.htmlFor = input.id;
    input.setAttribute("autocomplete", "off");
    row.append(label, moneyField ? node("span", "money-input", input, node("span", "unit")) : input);
    inputs[name] = input;
    const described = [];
    if (fieldHelp[name]) {
        const hint = node("p", "quiet", fieldHelp[name]);
        hint.id = `${name}-help`; row.append(hint); described.push(hint.id);
    }
    if (moneyField) {
        const range = sliders[name] = node("input"); range.type = "range"; range.min = "0"; range.step = "1";
        range.setAttribute("aria-label", `${title}: ползунок`);
        range.oninput = () => {
            input.value = money(Number(range.value));
            updateActions();
        };
        const fill = fills[name] = node("progress"); fill.setAttribute("aria-hidden", "true");
        row.append(node("span", "range-track", fill, range));
    }
    const error = errors[name] = node("p", "field-error"); error.id = `${name}-error`;
    error.setAttribute("aria-live", "polite"); row.append(error); described.push(error.id);
    input.setAttribute("aria-describedby", described.join(" "));
    input.oninput = () => {
        if (settingsProblem && revision === policy?.revision && policyAction && !settingsUncertain) {
            settingsProblem = "";
            el("settings-status").textContent = "";
        }
        updateActions();
    };
    el(toggle ? "switches" : moneyField ? "fields" : "advanced-fields").append(row);
}

function saveTab() {
    try { sessionStorage.setItem(storageKey, JSON.stringify(tabState)); return true; }
    catch { return false; }
}

function notice(text) {
    el("notice").textContent = text;
    tabState.notice = text;
    saveTab();
}

function lostReply(planId) {
    delete tabState.inFlight;
    tabState.uncertainPlan = planId ?? null;
    notice("Ответ потерян. Действие могло сохраниться, а исходный сеанс мог отправить запрос. " +
        (planId ? `После восстановления найдите план ${planId} в очереди или заданиях. ` : "После восстановления проверьте лимиты. ") +
        "Не повторяйте действие вслепую.");
}

function setBudgetCheck(id, blocked) {
    if (budgetChecks.has(id) === blocked) return;
    if (blocked) budgetChecks.add(id); else budgetChecks.delete(id);
    tabState.budgetChecks = [...budgetChecks];
    saveTab();
}

function send(message, planId) {
    if (!authorized || socket?.readyState !== WebSocket.OPEN) return false;
    if (priorityRevoke && Object.hasOwn(writes, message.type)) return false;
    if (message.type === "revoke" && reads.has(pending)) {
        if (queued && !reads.has(queued[0].type)) return false;
        const id = revokeSerial = revokeSerial % 0x7fffffff + 1;
        tabState.inFlight = {planId}; saveTab();
        socket.send(JSON.stringify({...message, revoke_id:id}));
        priorityRevoke = {id, planId};
        updateActions();
        return true;
    }
    if (pending) {
        if (!reads.has(pending) || (queued && !reads.has(queued[0].type)) || message.type === "view") return false;
        queued = [message, planId]; // A write replaces any deferred read; never replay a write.
        updateActions();
        return true;
    }
    pending = message.type;
    pendingPlan = planId;
    pendingVersion = selectionVersion;
    if (Object.hasOwn(writes, pending)) { tabState.inFlight = {planId}; saveTab(); }
    socket.send(JSON.stringify(message));
    updateActions();
    return true;
}

function node(tag, cls, ...children) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    n.append(...children);
    return n;
}

function button(text, click, cls, id) {
    const b = node("button", cls, text);
    b.type = "button"; b.onclick = click;
    if (id) b.id = id;
    return b;
}

function updateBadge(n, state) {
    const [label, kind] = states[state] ?? [state, "info"];
    const classes = `badge fd-state fd-${kind === "warn" ? "warning" : kind}`;
    if (n.textContent !== label) n.replaceChildren(...icon({warn:"Clock3", ok:"Check", error:"TriangleAlert", info:"Clock3"}[kind]), label);
    if (n.className !== classes) n.className = classes;
}

function badge(state) {
    const n = node("span");
    updateBadge(n, state);
    return n;
}

function familyMarkup(markup) {
    const t = document.createElement("template");
    t.innerHTML = markup; // Only markup generated by the local family (which escapes its parameters).
    return t.content;
}
const icon = name => fd ? [...familyMarkup(fd.icon(name)).children] : [];
const taskName = item => item.title || operations[item.operation] || item.model_id || `План ${item.plan_id}`;
const imageData = value => typeof value === "string" && /^data:image\/(?:png|jpe?g|webp);base64,[a-z0-9+/]+=*$/i.test(value);

function sourceLine(item) {
    const src = item.source_thread;
    if (!src || !/^T-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(src.id)) {
        return node("span", "task-source quiet", operations[item.operation] ?? item.model_id ?? "Задание XField");
    }
    const link = node("a", "task-source", src.title);
    link.href = `https://ampcode.com/threads/${src.id}`;
    link.target = "_blank"; link.rel = "noopener noreferrer"; link.title = src.title;
    return link;
}

function technical(item) {
    return node("details", "technical", node("summary", "", "Техданные"),
        params([["План", item.plan_id], ["Задание", item.job_id],
            ["Обновлено", item.updated_at ? at(item.updated_at) : null],
            ["Срок плана", item.expires_at ? at(item.expires_at) : null]]));
}

function row(item) {
    const {plan_id, job_id, state, updated_at} = item;
    const art = node("span", "job-art", ...icon("Pencil"));
    art.setAttribute("aria-hidden", "true");
    if (imageData(item.thumbnail)) {
        const img = node("img"); img.alt = ""; img.src = item.thumbnail; art.replaceChildren(img);
    }
    const meta = node("div", "job-meta", sourceLine(item));
    if (updated_at) {
        const stamp = new Date(updated_at * 1000);
        const time = node("time", "", stamp.toLocaleTimeString("ru-RU", {hour:"2-digit", minute:"2-digit"}));
        time.dateTime = stamp.toISOString(); time.title = at(updated_at);
        meta.append(time);
    }
    const control = button("", () => select(plan_id), "job");
    const title = node("strong", "", taskName(item));
    title.id = `title-${plan_id}`;
    control.dataset.plan = plan_id;
    control.append(title);
    const entry = node("li", "queue-entry", art, control, meta);
    entry.onclick = event => {
        if (event.target.closest("a, button")) return;
        control.focus({preventScroll:true});
        select(plan_id);
    };
    if (state === "COMPLETED") {
        const check = node("span", "job-done", ...icon("Check"));
        check.setAttribute("role", "img"); check.setAttribute("aria-label", "Выполнено");
        entry.append(check);
    } else {
        const status = badge(displayState(item)); status.id = `state-${plan_id}`;
        entry.append(status);
        control.setAttribute("aria-labelledby", `${title.id} ${status.id}`);
    }
    entry.dataset.plan = plan_id;
    if (job_id) entry.dataset.job = job_id;
    return entry;
}

function markSelection() {
    for (const control of el("queue").querySelectorAll(".job")) {
        control.setAttribute("aria-pressed", String(control.dataset.plan === selected));
        control.parentNode.classList.toggle("fd-selected", control.dataset.plan === selected);
    }
}

function select(id) {
    const item = items.get(id);
    if (!item || el("private").hidden) return;
    const needsReview = item.state === "CONSENT_REQUIRED";
    const fromDrawer = el("queue-drawer").open;
    if (fromDrawer) closeDrawer(false);
    const changed = selected !== id;
    selected = id;
    if (tabState.uncertainPlan === id || tabState.uncertainPlan === null) delete tabState.uncertainPlan;
    tabState.selected = id; saveTab();
    selectionVersion++;
    markSelection();
    clearReview();
    if (changed) generationOpen = false;
    if (needsReview) {
        if (send({type:"review", plan_id:id}, id)) emptyCard("Читаем снимок", "Согласие пока недоступно.");
        else showSummary(item);
    } else {
        showSummary(item);
        readPreview();
    }
    if (fromDrawer) el("review-title").focus();
    else el("inspector").scrollTop = 0;
}

function privateVisible(visible, keepSettings = false) {
    el("private").hidden = el("profile").hidden = el("queue-menu").hidden = el("settings-open").hidden = !visible;
    el("catalog-open").hidden = !visible;
    el("connection").classList.toggle("sr-only", visible);
    if (!visible) {
        closeDrawer(false);
        closeStage(false);
        if (!keepSettings && el("settings").open) el("settings").close();
    }
}

function resetCatalogCheck() {
    clearTimeout(catalogTimer);
    clearTimeout(priceTimer);
    deferredCatalog = undefined;
    el("catalog-check").disabled = false;
    if (el("catalog-results").contains(document.activeElement)) el("catalog-check").focus();
    el("catalog-results").replaceChildren();
    el("catalog-status").replaceChildren();
    delete el("catalog-status").dataset.state;
}

function clearCatalog() {
    el("catalog-dialog").close();
    el("catalog-only").hidden = true;
    clearKeyForm();
    resetCatalogCheck();
}

let catalogConnection, lastKeyRevision, keyMode, keyUncertain = tabState.keyInFlight === true;
const keyWriting = () => pending === "save_key" || pending === "delete_key";

function revealKey(visible) {
    el("key-input").type = visible ? "text" : "password";
    el("key-toggle").ariaLabel = visible ? "Скрыть ключ" : "Показать ключ";
}

function clearKeyForm() {
    if (!catalogConnection) return;
    el("key-input").value = "";
    revealKey(false);
    el("key-form").remove();
    catalogConnection = lastKeyRevision = keyMode = undefined;
}

function keyStatus(message, error = false) {
    el("key-status").textContent = message;
    el("key-status").dataset.error = error;
}

function showKey(mode, message = "", error = false) {
    const {state} = catalogConnection;
    if (state === "saved" || state === "empty") lastKeyRevision = catalogConnection.revision;
    keyMode = mode || (state === "empty" ? "edit" : "summary");
    const edit = keyMode === "edit", confirm = keyMode === "confirm";
    if (keyUncertain && !keyWriting()) {
        if (state === "saved" && keyMode === "summary") {
            const warning = "Подтверждение потеряно. Неизвестно, какой ключ сохранён. Перед проверкой замените ключ или удалите его.";
            message = message ? `${message} ${warning}` : warning;
            error = true;
        } else if (state === "empty" && !message) {
            message = "Введите ключ заново.";
        }
    }
    const input = el("key-input");
    input.value = "";
    input.removeAttribute("aria-invalid");
    revealKey(false);
    input.disabled = !edit || keyWriting();
    el("key-label").hidden = el("key-field").hidden = el("key-save").hidden = !edit;
    el("key-label").textContent = state === "empty" ? "Ключ API XField" : "Новый ключ API XField";
    el("key-state").hidden = edit;
    const saved = error ? "На этом ПК уже есть ключ XField" : "Ключ XField сохранён";
    el("key-state").textContent = edit ? "" : confirm ? "Удалить ключ XField с этого компьютера?" :
        state === "saved" ? saved : state === "broken" ? "Не удалось прочитать ключ XField" : "Хранилище ключей недоступно";
    el("key-help").textContent = edit ? "Ключ сохранится на этом компьютере для текущего пользователя Windows. Каталоги запрашиваются отдельно." :
        confirm ? "Для следующей проверки придётся снова ввести ключ. Удаление с компьютера не отзывает ключ в XField." :
        state === "saved" ? "Локальная копия доступна текущему пользователю Windows." :
        state === "broken" ? "Замените ключ или удалите его с этого компьютера." : "Проверьте доступ к локальному хранилищу Windows.";
    el("key-replace").hidden = el("key-delete").hidden = edit || confirm || state === "unavailable";
    el("key-confirm").hidden = !confirm;
    el("key-cancel").hidden = !confirm && (!edit || state === "empty");
    for (const button of el("key-form").querySelectorAll("button")) button.disabled = keyWriting();
    el("catalog-check").disabled = state !== "saved" || keyUncertain || edit || confirm;
    keyStatus(message, error);
}

function writeKey(type) {
    const save = type === "save_key";
    if (!catalogConnection || keyMode !== (save ? "edit" : "confirm") || keyWriting()) return;
    const input = el("key-input");
    if (save && !/^[!-~]{1,4096}$/.test(input.value)) {
        input.setAttribute("aria-invalid", "true");
        keyStatus(input.value.length > 4096 ? "Ключ длиннее 4096 символов. Проверьте вставленное значение." :
            "Введите ключ без пробелов, используя латинские буквы, цифры и знаки ASCII.", true);
        input.focus();
        return;
    }
    // Never put credentials through send(): it may queue a click behind a read.
    if (pending || queued || priorityRevoke || !authorized || socket?.readyState !== WebSocket.OPEN) {
        keyStatus("Дождитесь обновления и повторите действие.", true);
        return;
    }
    // Persist only a boolean before sending. Reloading cannot tell which key won.
    tabState.keyInFlight = true;
    if (!saveTab()) {
        if (!keyUncertain) delete tabState.keyInFlight;
        showKey(keyMode, "Хранилище вкладки недоступно. Изменение не отправлено.", true);
        el("key-status").focus();
        return;
    }
    const {revision} = catalogConnection;
    pending = type;
    try {
        socket.send(JSON.stringify(save ? {type, revision, key:input.value} : {type, revision}));
    } catch {
        socket.close();
    }
    showKey(keyMode, save ? "Сохраняем ключ…" : "Удаляем ключ…");
    el("key-status").focus();
}

function mountKeyForm() {
    el("catalog-mode").before(el("key-template").content.cloneNode(true));
    const input = el("key-input");
    el("key-toggle").onclick = () => revealKey(input.type === "password");
    input.oninput = () => { input.removeAttribute("aria-invalid"); keyStatus(""); };
    el("key-form").onsubmit = event => { event.preventDefault(); writeKey("save_key"); };
    el("key-confirm").onclick = () => writeKey("delete_key");
    el("key-replace").onclick = () => { resetCatalogCheck(); showKey("edit"); input.focus(); };
    el("key-delete").onclick = () => { resetCatalogCheck(); showKey("confirm"); el("key-cancel").focus(); };
    el("key-cancel").onclick = () => {
        const focus = keyMode === "confirm" ? "key-delete" : "key-replace";
        showKey();
        (keyMode === "edit" ? input : el(focus)).focus();
    };
    el("key-form").onkeydown = event => {
        if (event.key === "Escape" && !event.isComposing && keyMode !== "summary") {
            event.preventDefault();
            el("key-cancel").click();
        }
    };
}

function keyReply(data) {
    if (data.type !== "connection" || !data.connection) {
        keyUncertain = true;
        clearCatalog();
        send({type:"view"});
        return;
    }
    const messages = {saved:"", deleted:"Ключ удалён с компьютера.", invalid:"Проверьте ключ и введите его заново.",
        changed:"Состояние ключа изменилось. Ваше действие не выполнено.", busy:"Хранилище занято. Повторите позже."};
    const invalid = data.state === "invalid" && data.connection.revision === catalogConnection.revision;
    const success = data.state === "saved" || data.state === "deleted";
    // A failed retry settles only that retry, not the earlier unacknowledged write.
    if (success) keyUncertain = false;
    else if (data.state === "error" && data.connection.revision !== catalogConnection.revision) keyUncertain = true;
    if (!keyUncertain) {
        delete tabState.keyInFlight;
        saveTab();
    }
    catalogConnection = data.connection;
    showKey(invalid ? "edit" : undefined, messages[data.state] ?? "Не удалось подтвердить изменение ключа. Проверьте состояние хранилища.", !success);
    if (invalid) el("key-input").setAttribute("aria-invalid", "true");
    // A held Enter must not start a provider request after saving.
    (keyMode === "edit" ? el("key-input") : data.state === "saved" ? el("key-state") : el("key-status")).focus();
}

function catalogView({mode, catalog_only: only = false, connection}) {
    const parent = el(only ? "catalog-only" : "catalog-dialog");
    if (el("catalog").parentElement !== parent) {
        clearCatalog();
        parent.append(el("catalog"));
    }
    el("catalog-only").hidden = !only;
    el("catalog-close").hidden = el("notice").hidden = only;
    const managed = only && mode !== "simulate" && connection;
    if (managed && (connection.revision !== catalogConnection?.revision || connection.state !== catalogConnection?.state)) {
        if (!catalogConnection) mountKeyForm();
        const changed = (connection.state === "saved" || connection.state === "empty") &&
            lastKeyRevision !== undefined && connection.revision !== lastKeyRevision;
        resetCatalogCheck();
        catalogConnection = connection;
        showKey(undefined, changed && !keyUncertain ? "Ключ изменился. Сверьте его состояние." : "", changed);
    } else if (!managed && catalogConnection) {
        clearKeyForm();
        resetCatalogCheck();
    }
    const hint = managed ? "" : mode === "simulate" ? "Имитация. Используются тестовые данные без обращения к XField." :
        only ? "Запрос каталогов XField." : "Проверим каталоги и защищённое соединение с серверами скачивания из профиля.";
    el("catalog").dataset.mode = mode;
    if (el("catalog-mode").textContent !== hint) el("catalog-mode").textContent = hint;
}

function expirePrices() {
    clearTimeout(priceTimer);
    let next = Infinity;
    for (const details of el("catalog-results").querySelectorAll("[data-price-until]")) {
        const remaining = Number(details.dataset.priceUntil) * 1000 - Date.now();
        if (remaining > 0) {
            next = Math.min(next, remaining);
            continue;
        }
        delete details.dataset.priceUntil;
        const box = details.querySelector(".catalog-calc, .catalog-rates");
        if (box?.contains(document.activeElement)) details.querySelector("summary").focus();
        box?.remove();
        details.querySelector(".catalog-price").textContent = "Срок тарифа истёк. Проверьте каталоги снова";
    }
    if (Number.isFinite(next)) priceTimer = setTimeout(expirePrices, Math.min(next, 2147483647));
}

function catalogTariff(details, {price, schema, price_present, price_expired, price_until, price_reason, rates_only}) {
    if (price_expired) return "Срок тарифа истёк";
    if (price_reason === "conflict") return "Ставки в каталоге расходятся";
    if (!price) return price_present ? "Тариф не подтверждён" : "Цена неизвестна";
    if (price_until) details.dataset.priceUntil = price_until;
    const {rates, currency, unit} = price;
    const timed = unit === "second";
    const label = rate => {
        const [whole, fraction = ""] = rate.split(".");
        return `${whole},${fraction.padEnd(2, "0")}\u00a0${currency} за ${timed ? "секунду" : "запрос"}`;
    };
    if (rates_only && (timed || !Object.hasOwn(rates, ""))) {
        const list = node("details", "catalog-structure catalog-rates", node("summary", "", "Ставки из каталога"),
            node("p", "quiet", "Ограничения модели не позволяют рассчитать итог по этим параметрам."));
        for (const [key, rate] of Object.entries(rates)) list.append(node("p", "", (key ? `${key}: ` : "") + label(rate)));
        details.append(list);
        return "Только ставки";
    }
    const resolution = schema?.properties?.resolution;
    const sizes = Object.hasOwn(rates, "") ? [""] : resolution?.enum ?? [];
    if (!sizes.some(key => Object.hasOwn(rates, key))) return "Нет ставки для доступных разрешений";
    const size = node("select");
    const box = node("div", "catalog-calc");
    if (sizes[0]) {
        for (const key of sizes) {
            const missing = !Object.hasOwn(rates, key);
            const option = new Option(missing ? `${key} · нет ставки` : key, key);
            option.disabled = missing;
            size.append(option);
        }
        size.value = resolution.default ?? sizes.find(key => Object.hasOwn(rates, key));
        box.append(node("label", "", "Разрешение", size));
    }
    const duration = schema?.properties?.duration;
    const seconds = node("input");
    const time = node("span");
    if (timed && ["integer", "number"].includes(duration?.type) && Number.isSafeInteger(duration.minimum) &&
        Number.isSafeInteger(duration.maximum) && duration.minimum > 0 && duration.maximum >= duration.minimum &&
        duration.maximum <= 3600) {
        seconds.type = "range";
        seconds.min = duration.minimum;
        seconds.max = duration.maximum;
        seconds.value = duration.default ?? 5;
        box.append(node("label", "", time, seconds));
    }
    const result = node("output");
    const update = () => {
        if (price_until && Date.now() >= price_until * 1000) return expirePrices();
        const count = seconds.value || "1";
        time.textContent = `Длительность: ${count} с`;
        seconds.setAttribute("aria-valuetext", `${count} с`);
        const rate = rates[size.value];
        if (rate == null) {
            result.value = "Выберите разрешение со ставкой";
            return `Нет ставки для ${size.value}`;
        }
        if (timed && !seconds.value) {
            result.value = label(rate);
            return;
        }
        // Preserve every decimal place until rounding the total up to cents, as in Adapter._price.
        const [whole, fraction = ""] = rate.split(".");
        const scale = 10n ** BigInt(fraction.length);
        const cents = (BigInt(whole + fraction) * BigInt(count) * 100n + scale - 1n) / scale;
        const total = `${cents / 100n},${String(cents % 100n).padStart(2, "0")}\u00a0${currency}`;
        result.value = `${decimal(rate)} × ${count} ${timed ? "с " : ""}→ ${total}`;
        return [total, size.value, timed ? `${count} с` : ""].filter(Boolean).join(" · ");
    };
    if (box.childElementCount) {
        seconds.oninput = size.onchange = () => {
            const summary = update();
            if (summary) details.querySelector(".catalog-price").textContent = summary;
        };
        box.append(result);
        details.append(box);
        return update() ?? "Тариф по разрешению";
    }
    return label(rates[""]);
}

function catalogGroup(kind, title, catalogs) {
    const {state, models, reason} = catalogs.find(entry => entry.kind === kind) ?? {state:"error", models:[]};
    const errors = {dns:"DNS не нашёл адрес XField.", tls:"Не удалось установить защищённое соединение (TLS).",
        route:"Не удалось подтвердить сетевой адрес.",
        network:"Не удалось получить ответ по сети.", server:"Ошибка сервера XField. Повторите позже.",
        invalid:"Формат ответа XField не соответствует каталогу."};
    const labels = {ok:`Прочитан · моделей: ${models.length}`, empty:"Каталог пуст", denied:"Доступ запрещён",
        error:Object.hasOwn(errors, reason) ? errors[reason] : "Ошибка чтения"};
    const comparison = {match:"Схема совпадает", unmapped:el("catalog-only").hidden ? "Нет в профиле" : "",
        disabled:"Модель отключена", simulation_only:"Только имитация",
        mismatch:"Схема отличается от профиля", invalid:"Нужна сверка схемы"};
    const reasons = {schema_unsafe:"Схема требует запрещённое поле или допускает небезопасную передачу данных.",
        schema_unsupported:"Manual не смог проверить ограничения схемы. Отправка заблокирована.",
        schema_missing:"В каталоге нет описания входных данных.",
        schema_conflict:"Схемы input_schema и xfield.input_schema различаются.",
        schema_mismatch:"Перед отправкой сверьте параметры модели с локальным профилем.",
        simulation_only:"Передача MP4 провайдеру пока не поддерживается."};
    const section = node("section", "catalog-group", node("h3", "", title), node("p", "catalog-state", labels[state]));
    section.dataset.kind = kind;
    section.dataset.state = state;
    for (const model of models) {
        const summary = node("summary", "", node("strong", "", model.id));
        const details = node("details", "request catalog-model", summary);
        const price = catalogTariff(details, model);
        const status = comparison[model.state];
        summary.append(node("span", "quiet", node("span", "catalog-price", price), status ? ` · ${status}` : ""));
        details.dataset.state = model.state;
        const inputs = model.schema?.properties;
        if (reasons[model.reason]) details.append(node("p", "quiet", reasons[model.reason]));
        if (model.excluded?.length) {
            const omitted = [];
            if (model.excluded.includes("webhook_url")) omitted.push("адрес уведомлений");
            if (model.excluded.includes("loras")) omitted.push("LoRA");
            if (model.excluded.some(name => name === "character" || name === "characters")) omitted.push("персонажей");
            details.append(node("p", "quiet", `MCP не передаёт ${omitted.join(", ")}.`));
        }
        if (inputs?.image_urls?.maxItems) details.append(node("p", "", `Исходные изображения: до ${inputs.image_urls.maxItems}`));
        if (inputs?.image_size?.enum) details.append(node("p", "", `Варианты размера: ${inputs.image_size.enum.join(", ")}`));
        if (inputs?.duration?.minimum && inputs.duration.maximum) details.append(node("p", "",
            `Длительность: ${inputs.duration.minimum}–${inputs.duration.maximum} с`));
        if (inputs?.resolution?.enum && !details.querySelector("select")) details.append(node("p", "",
            `Разрешения: ${inputs.resolution.enum.join(", ")}`));
        if (model.price_shape) details.append(node("details", "catalog-structure", node("summary", "", "Структура тарифа"),
            node("p", "quiet", "Для расчёта нужны точная ставка, валюта и единица оплаты. Числа ниже не подтверждают стоимость."),
            node("pre", "", JSON.stringify(model.price_shape, null, 2))));
        if (model.schema) details.append(node("details", "catalog-structure", node("summary", "", "Структура входных данных"),
            node("p", "quiet", `Источник: ${model.schema_source === "both" ? "input_schema и xfield.input_schema" : model.schema_source}`),
            node("pre", "catalog-schema", JSON.stringify(model.schema, null, 2))));
        section.append(details);
    }
    return section;
}

// Yield to queue reads and owner actions without occupying or replacing the queued click.
function requestCatalog(type) {
    if (pending || queued || priorityRevoke) {
        deferredCatalog = type;
        return;
    }
    deferredCatalog = undefined;
    send(type === "catalog" && catalogConnection ? {type, revision:catalogConnection.revision} : {type});
}

function showCatalog({state, catalogs, delivery = [], api_responded: apiReached}) {
    if (state === "pending") {
        catalogTimer = setTimeout(() => requestCatalog("catalog_status"), 750);
        return;
    }
    const recheck = state === "changed" || state === "unavailable";
    if (recheck) resetCatalogCheck();
    const messages = {busy:"Уже идёт другая проверка. Повторите позже.", cancelled:"Проверка отменена.",
        changed:catalogConnection ? "Состояние ключа изменилось. Проверьте каталоги заново." : "Профиль изменился. Проверьте каталоги заново.",
        unavailable:"Не удалось прочитать ключ. Проверьте доступ к хранилищу Windows.",
        error:"Не удалось проверить каталоги.", ready:"Оба каталога прочитаны.",
        partial:"Прочитан только один каталог."};
    if (state === "ready") {
        const groups = [catalogGroup("image", "Изображения", catalogs), catalogGroup("video", "Видео", catalogs)];
        const read = groups.filter(group => ["ok", "empty"].includes(group.dataset.state)).length;
        state = ["error", "partial", "ready"][read];
        if (catalogs.length === 2 && catalogs.every(group => group.reason === "tls")) {
            messages.error = "Проверка TLS не прошла. Manual не отправил ключ.";
        } else if (groups.every(group => group.dataset.state === "denied")) {
            messages.error = "XField отклонил оба запроса. Проверьте ключ и права аккаунта.";
        }
        const simulated = el("catalog").dataset.mode === "simulate";
        const api = simulated ? "Имитация: сетевых запросов нет." : apiReached ?
            "XField ответил по защищённому соединению (TLS)." : "Нет подтверждённого ответа от API XField.";
        const passed = delivery.filter(value => value === "ok").length;
        const summary = delivery.length ? `Серверы скачивания · TLS: ${passed} из ${delivery.length}` :
            "Серверы скачивания не проверены";
        const details = node("details", "technical", node("summary", "", summary), node("p", "", api));
        if (!delivery.length) {
            if (!simulated) details.append(node("p", "", "Для проверки нужны домены скачивания в рабочем профиле."));
        } else {
            const causes = {dns:"ошибка DNS", tls:"ошибка TLS", route:"адрес не подтверждён", network:"нет соединения",
                unchecked:"истекло время проверки", error:"не удалось проверить"};
            delivery.forEach((reason, index) => {
                if (reason !== "ok") details.append(node("p", "", `Сервер ${index + 1}: ${causes[reason]}.`));
            });
            details.append(node("p", "", "Проверили соединение без скачивания файлов и передачи ключа серверам выдачи."));
            if (passed !== delivery.length) {
                details.open = true;
                if (state === "ready") {
                    state = "partial";
                    messages.partial = "Оба каталога прочитаны. Проверьте подключение к серверам скачивания.";
                }
            } else if (state === "ready") {
                messages.ready = "Оба каталога прочитаны. Серверы скачивания доступны по TLS.";
            }
        }
        el("catalog-results").replaceChildren(details, ...groups);
        expirePrices();
    }
    const status = el("catalog-status");
    status.textContent = messages[state] ?? messages.error;
    status.dataset.state = state;
    if (catalogConnection) {
        el("key-replace").disabled = el("key-delete").disabled = false;
        if (recheck) send({type:"view"});
    }
    el("catalog-check").disabled = false;
    if (document.activeElement === status) el("catalog-check").focus({preventScroll:true});
}

el("catalog-open").onclick = () => {
    el("catalog-dialog").showModal();
    el("catalog-title").focus();
};
el("catalog-close").onclick = () => el("catalog-dialog").close();
el("catalog-check").onkeydown = event => {
    if (event.key === "Enter" && event.repeat) event.preventDefault();
};
el("catalog-check").onclick = () => {
    if (!authorized || el("catalog-check").disabled || (catalogConnection && keyUncertain)) return;
    const status = el("catalog-status");
    status.textContent = "Проверяем каталоги…";
    status.dataset.state = "pending";
    status.focus({preventScroll:true});
    el("catalog-check").disabled = true;
    if (catalogConnection) {
        keyStatus("");
        el("key-replace").disabled = el("key-delete").disabled = true;
    }
    el("catalog-results").replaceChildren();
    clearTimeout(priceTimer);
    requestCatalog("catalog");
};

function view(data) {
    el("read-status").textContent = "";
    const mode = data.mode === "simulate" ? "Имитация" : data.catalog_only ? "XField" : "Рабочий профиль";
    const connection = `Панель подключена. ${mode}.`;
    if (el("connection").textContent !== connection) el("connection").textContent = connection;
    privateVisible(!data.catalog_only);
    catalogView(data);
    if (data.catalog_only) {
        el("connection").classList.add("sr-only");
        return;
    }
    if (policy && policy.revision !== data.policy.revision && el("catalog-status").dataset.state) {
        showCatalog({state:"changed"});
    }
    policy = data.policy; policyAction = data.policy_action;
    const b = data.budget;
    available = b.available;
    const header = {mode, pause:policy.paused ? "Пауза включена" : "Без паузы",
        budget:`Локальный остаток ${money(available)} ${b.currency}`, slots:`${b.active} / ${data.effective_slots}`};
    for (const [key, value] of Object.entries(header)) {
        const part = el(`profile-${key}`);
        if (part.textContent === value) continue;
        part.replaceChildren(...(key === "budget" ? icon("Wallet") : key === "slots" ? icon("Columns2") : []), value);
        if (key === "slots") {
            const description = `Занято ${b.active} из ${data.effective_slots} мест`;
            part.setAttribute("aria-label", description);
            part.title = `${description}. ${el("profile-slots-help").textContent}`;
        }
    }
    if (snapshot && !reviewFresh(snapshot)) clearTimeout(expiryTimer);
    const budgetMoney = cents => `${money(cents)}\u00a0${b.currency}`;
    el("budget-totals").replaceChildren(
        node("div", "budget-lead", node("span", "", "Локально доступно сегодня"), node("strong", "", budgetMoney(b.available))),
        node("div", "budget-limit", node("span", "", "Суточный предел"), node("strong", "", budgetMoney(b.daily))));
    el("budget-breakdown").replaceChildren(params([["Факт", budgetMoney(b.fact)], ["Оценка", budgetMoney(b.estimate)],
        ["Резерв", budgetMoney(b.reserved)], ["Исход неизвестен", budgetMoney(b.uncertain)]]));
    const key = JSON.stringify([data.plans, data.waiting.map(({action, ...row}) => row), data.jobs]);
    const plans = data.plans.map(p => ({...p, state:"CONSENT_REQUIRED"}));
    const active = data.jobs.filter(j => !terminal.has(j.state));
    const recent = data.jobs.filter(j => terminal.has(j.state));
    items = new Map([...plans, ...data.waiting, ...active, ...recent].map(x => [x.plan_id, x]));
    for (const id of budgetChecks) if (items.get(id)?.state !== "CONSENT_REQUIRED") setBudgetCheck(id, false);
    for (const [id, review] of reviewedPlans) {
        const item = items.get(id);
        if (item?.state !== "CONSENT_REQUIRED") reviewedPlans.delete(id);
        else if (overBudget(review.amount)) setBudgetCheck(id, true);
    }
    if (listing !== key) {
        const activeControl = document.activeElement;
        const focused = activeControl.closest(".queue-entry");
        listing = key;
        for (const [id, group] of Object.entries({plans, waiting:data.waiting, jobs:active, recent})) {
            el(id).replaceChildren(...group.map(row));
        }
        const count = plans.length + data.waiting.length + active.length;
        el("queue-count").textContent = count;
        el("queue-empty").hidden = count > 0;
        el("recent-empty").hidden = recent.length > 0;
        markSelection();
        if (focused) {
            const fallback = el("queue-drawer").open ? el("queue-close") : el("queue-title");
            const entry = [...el("queue").querySelectorAll(".queue-entry")].find(b => b.dataset.plan === focused.dataset.plan);
            (entry?.querySelector(activeControl.localName) ?? fallback).focus();
        }
    }
    waiting = new Map(data.waiting.map(p => [p.plan_id, p.action]));
    const item = items.get(selected);
    // The journal is authoritative: remove the private snapshot once it is no longer reviewable.
    if (item?.state !== "CONSENT_REQUIRED" || (!snapshot && queued?.[0].type !== "review")) {
        if (item) showSummary(item);
        else if (selected) emptyCard("План больше не в очереди", `План ${selected}. Сверьте решение и состояние в очереди или недавних.`);
        else if (!el("review").hasChildNodes()) emptyCard("Выберите задачу", "Планы этой сессии и задания общего журнала появятся в очереди.");
    }
    if (!el("settings").open) loadPolicy();
    else if (!settingsUncertain) el("settings-status").textContent = revision === policy.revision ? settingsProblem :
        "Лимиты изменились в другом окне. Черновик сохранён здесь. Закройте и откройте окно для сверки.";
    updateActions();
}

let waiting = new Map(), generationOpen = false;
function clearReview() {
    generationOpen = el("generation-params")?.open ?? generationOpen;
    snapshot = summaryKey = selectedDetails = undefined;
    clearTimeout(expiryTimer);
    el("review").replaceChildren();
    clearPreview();
}

function clearPreview() {
    previewKey = previewCheck = undefined;
    previewDecodeFailed = false;
    el("preview-status").hidden = previewRefs.hidden = true;
    el("preview-status").textContent = "";
    previewRefs.replaceChildren();
    showInputs([]);
}

function emptyStage(title, hint) {
    el("stage-empty").querySelector("h2").textContent = title;
    el("stage-empty").querySelector("p").textContent = hint;
}

function focusInCard() {
    const focused = document.activeElement;
    return el("review").contains(focused) || el("stage").contains(focused);
}

function reviewFresh(data) {
    return data != null && data === snapshot && data.policyRevision === policy?.revision;
}

function overBudget(amount) {
    return available < Math.round(Number(amount) * 100);
}

function reviewBlock(data, amount) {
    if (data.policyRevision !== policy?.revision || data.blocked === "POLICY_CHANGED") return "POLICY_CHANGED";
    if (Date.now() >= data.deadline) return "PLAN_EXPIRED";
    if (obsolete.has(data.blocked)) return data.blocked;
    if (policy?.enabled === false || data.blocked === "PAYMENT_DISABLED") return "PAYMENT_DISABLED";
    if (policy?.paused || data.blocked === "PAUSED") return "PAUSED";
    if (overBudget(amount)) return "BUDGET_LIMIT";
    if (budgetChecks.has(data.plan_id) || data.blocked === "BUDGET_LIMIT") return "REVIEW_REQUIRED";
    return data.blocked;
}

function readPreview() {
    const item = items.get(selected);
    if (el("private").hidden || !item || item.state === "CONSENT_REQUIRED") return;
    send({type:"preview", plan_id:selected, details:true}, selected);
}

function previewNotice(reason) {
    if (previewDecodeFailed) reason = [reason, "Часть кадров не удалось прочитать."].filter(Boolean).join(" ");
    const status = el("preview-status");
    if (status.textContent !== reason) status.textContent = reason;
    status.hidden = !reason;
    if (el("viewer").hidden) emptyStage("Предпросмотр недоступен", reason);
}

async function showPreview(data, version) {
    const id = data.plan_id;
    const current = () => version === selectionVersion && selected === id && items.has(id) &&
        items.get(id).state !== "CONSENT_REQUIRED" && !el("private").hidden;
    if (!current()) return;
    selectedDetails = data.details ?? null;
    const item = items.get(id);
    showSummary(item);
    const refs = selectedDetails ? (data.references ?? []).filter(ref => imageData(ref?.preview)) : [];
    const result = selectedDetails && item.state === "COMPLETED" && imageData(data.result?.preview) ? data.result : null;
    const compare = data.operation === "image.edit" && data.comparable === true && refs.length === 1 && Boolean(result);
    const reason = data.reason || (result ? "" : "Нет доступного локального результата для этой сессии.");
    const key = JSON.stringify([refs, result, compare]);
    if (key === previewKey) {
        previewCheck = undefined; // The latest reply can match what's visible and still supersede a pending decode.
        previewNotice(reason);
        return;
    }
    if (key === previewCheck?.key) {
        previewCheck.reason = reason;
        return;
    }
    const sameInputs = previewKey && JSON.stringify(refs) === JSON.stringify(references);
    // Drop the old result as soon as the server no longer attests to that exact file.
    if (!sameInputs) clearPreview();
    else if (resultFrame && (result?.preview !== resultFrame.preview || canCompare !== compare)) {
        previewKey = undefined; // The rendered state no longer represents that key.
        resultFrame = null; canCompare = false;
        renderMode("single", inputIndex);
    }
    const check = previewCheck = {key, reason};
    const decodes = await Promise.all([...refs, ...(result ? [result] : [])].map(async ref => {
        const img = new Image(); img.src = ref.preview;
        try { await img.decode(); return true; } catch { return false; }
    }));
    if (!current() || previewCheck !== check) return;
    previewCheck = undefined;
    previewKey = key;
    const valid = refs.filter((_, i) => decodes[i]);
    const validResult = result && decodes[refs.length] && items.get(id).state === "COMPLETED" ? result : null;
    if (!sameInputs || !valid.length || valid.length !== references.length) showInputs(valid, validResult, compare && valid.length === 1);
    else {
        resultFrame = validResult; canCompare = Boolean(validResult && compare);
        renderMode(mode === "result" && !resultFrame ? "single" : mode, inputIndex);
    }
    if (!sameInputs || valid.length !== refs.length || !previewRefs.hasChildNodes()) {
        previewRefs.replaceChildren(...(valid.length ? [referenceSection(valid, mode === "single" ? inputIndex : -1)] : []));
        previewRefs.hidden = !valid.length;
    }
    previewDecodeFailed = decodes.includes(false);
    previewNotice(check.reason);
}

function displayState(item) {
    const review = item?.state === "CONSENT_REQUIRED" && reviewedPlans.get(item.plan_id);
    if (review) return reviewBlock(review, review.amount) ?? item.state;
    if (item?.state === "CONSENT_REQUIRED" && budgetChecks.has(item.plan_id)) {
        return overBudget(item.amount) ? "BUDGET_LIMIT" : "REVIEW_REQUIRED";
    }
    return item.state;
}

function approvalState(data) {
    const block = reviewFresh(data) ? reviewBlock(data, data.amount) : "POLICY_CHANGED";
    if (block === "POLICY_CHANGED") return [block, "Лимиты изменились. Сверьте очередь и подготовьте новый план."];
    if (block === "PLAN_EXPIRED") return [block, "Срок снимка или тарифа истёк. Нужно подготовить новый план."];
    if (block === "REVIEW_REQUIRED") return [block, "Остаток восстановился. Выберите план снова, чтобы проверить актуальный снимок."];
    if (block === "BUDGET_LIMIT") return [block, "Недостаточно локального остатка. Сверьте очередь и лимиты."];
    if (block === "PAUSED") return [block, "Включена пауза новых отправок."];
    if (block === "PAYMENT_DISABLED") return [block, "Новые платные отправки выключены."];
    if (block) return [block, `Разрешение недоступно: ${block}.`];
    if (data.preview === "failed") return ["CONSENT_REQUIRED", "Превью недоступно. Разрешение выключено."];
    if (data.preview !== "ready") return ["CONSENT_REQUIRED", "Проверяем превью."];
    return [null, "Отправить сможет только исходная сессия."];
}

function updateActions() {
    const busy = Boolean(priorityRevoke) || Object.hasOwn(writes, pending) || Object.hasOwn(writes, queued?.[0].type);
    const setText = (id, value) => { const n = el(id); if (n && n.textContent !== value) n.textContent = value; };
    const disable = (id, value, focusTo) => {
        const b = el(id);
        if (!b) return;
        if (value && b === document.activeElement) el(focusTo).focus({preventScroll:true});
        b.disabled = value;
    };
    const msg = !priorityRevoke && queued && busy ? "Действие ждёт завершения чтения." : "Дождитесь ответа на предыдущее действие.";
    const locked = settingsWriting();
    setText("write-status", busy ? msg : "");
    setText("settings-write-status", locked ? (pending === "save_policy" ? "Сохраняем лимиты. Ждём подтверждения." :
        "Сохранение лимитов ждёт завершения чтения.") : busy ? msg : "");
    if (el("settings").open) {
        const active = document.activeElement;
        if (locked && [el("settings-close"), el("save"), ...Object.values(inputs), ...Object.values(sliders)].includes(active)) {
            el("settings-write-status").focus({preventScroll:true});
        }
        // Chrome can dispatch a non-cancelable close request without active user input.
        el("settings").setAttribute("closedby", locked ? "none" : "closerequest");
        el("settings-close").disabled = locked;
        validateDraft(locked);
        if (!busy && active === el("settings-write-status")) el("settings-close").focus({preventScroll:true});
        disable("save", busy || !policyAction || settingsUncertain || revision !== policy?.revision || !draftChanges,
            locked ? "settings-write-status" : "settings-close");
    }
    disable("revoke", busy || !waiting.has(selected), "decision");
    for (const row of el("plans").querySelectorAll(".job")) {
        updateBadge(row.parentNode.querySelector(".badge"), displayState(items.get(row.dataset.plan)));
    }
    if (!snapshot) return;
    const [block, message] = approvalState(snapshot);
    updateBadge(el("review").querySelector(".review-head .badge"), block ?? "CONSENT_REQUIRED");
    setText("approval-status", message);
    setText("review-budget", `Локальный остаток ${money(available)}\u00a0${policy?.currency ?? snapshot.currency}; ` +
        `потолок ${decimal(snapshot.ceiling)}\u00a0${snapshot.currency}.`);
    disable("allow", busy || Boolean(block), "decision");
    disable("deny", busy || obsolete.has(block), "decision");
}

function emptyCard(title, hint) {
    const key = JSON.stringify([title, hint]);
    if (summaryKey === key) return;
    const restore = focusInCard();
    clearReview();
    summaryKey = key;
    emptyStage("Просмотр входов", "Входы доступны при проверке снимка в исходной сессии.");
    addTitle(title);
    el("review").append(node("p", "quiet", hint));
    if (restore) el("review-title").focus();
}

function addTitle(text, state, item, jump = false) {
    const head = node("div", "");
    if (state) {
        const meta = node("div", "review-head", badge(state));
        if (jump) meta.append(button("К решению ↓", () => el("decision").focus(), "", "decision-link"));
        head.append(meta);
    }
    const title = node("h2", "review-title", text);
    title.id = "review-title"; title.tabIndex = -1;
    head.append(title);
    if (item) head.append(sourceLine(item));
    el("review").append(head);
}

function params(pairs) {
    const dl = node("dl", "params");
    for (const [label, value, cls] of pairs) if (value != null) dl.append(node("dt", cls, label), node("dd", cls, String(value)));
    return dl;
}

function dimensionsRatio(width, height) {
    if (![width, height].every(n => Number.isSafeInteger(n) && n > 0)) return null;
    let a = width, b = height;
    while (b) [a, b] = [b, a % b];
    return `${width / a}:${height / a}`;
}

function snapshotParams(data, operation) {
    const {seed, steps, duration, orientation, resolution, image_size: size, aspect_ratio, output_format, format, audio} = data.body;
    const dimensions = typeof size === "string" ? size : size?.width && size?.height ? `${size.width} × ${size.height}` : null;
    const heading = node("summary", "", "Параметры генерации");
    heading.id = "generation-heading";
    const detail = node("details", "request generation", heading, params([
        ["Разрешение", resolution ?? dimensions], ["Ориентация", orientation],
        ["Пропорции", aspect_ratio ?? dimensionsRatio(size?.width, size?.height)],
        ["Формат файла", output_format ?? format ?? (operation?.startsWith("image.") ? "Не задан" : null)],
        ["Seed", seed ?? "авто"], ["Шаги", data.body.num_inference_steps ?? steps], ["Длительность", duration == null ? null : `${duration}\u00a0с`],
        ["Звук", audio == null ? null : (audio ? "Вкл." : "Выкл.")]]));
    detail.id = "generation-params";
    detail.open = generationOpen;
    return [params([["Модель", data.model_id], ["Количество", data.count]]), detail];
}

function instruction(data) {
    return node("section", "instruction", node("h3", "", "Инструкция"), node("p", "", data.body.prompt));
}

function referenceSection(references, active) {
    const refs = node("div", "ref-list");
    for (const [i, ref] of references.entries()) {
        const img = node("img", ""); img.alt = ""; img.src = ref.preview;
        const pick = button("", () => {
            showMode("single", i);
            if (narrow.matches) el("canvas").focus();
        });
        pick.setAttribute("aria-label", `Показать вход ${ref.number}: ${ref.name}`);
        pick.setAttribute("aria-pressed", String(i === active));
        pick.append(node("span", "ref-picture", img, node("span", "mark", ...icon("Check"))));
        const caption = node("figcaption", "", `${ref.name} `, ...icon("Search"));
        caption.title = `${ref.name} · ${ref.width} × ${ref.height}`;
        refs.append(node("figure", "", pick, caption));
    }
    return node("section", "refs", node("h3", "", "Исходные кадры"), refs);
}

function fullRequest(data, files, id) {
    const raw = node("details", "request", node("summary", "", "Полный запрос"),
        node("pre", "", JSON.stringify(data.body, null, 2)), node("p", "hint", `SHA-256 снимка: ${data.request_sha256}`));
    raw.id = id;
    raw.querySelector("summary").id = `${id}-heading`;
    if (files.length) {
        const names = node("ol", "");
        for (const ref of files) names.append(node("li", "", `${ref.name}${ref.width ? ` · ${ref.width} × ${ref.height}` : ""} · SHA-256: ${ref.sha256}`));
        raw.append(node("p", "hint", "Файлы запроса в порядке отправки. Двоичные данные не показаны."), names);
    }
    return raw;
}

function decision(data) {
    const section = node("section", "decision");
    section.id = "decision"; section.tabIndex = -1;
    section.setAttribute("aria-label", "Решение");
    if (data.amount != null) {
        const estimate = node("p", "estimate", "Оценка", node("strong", "", amount(data)));
        estimate.id = "estimate";
        section.append(estimate);
    }
    const activity = node("p", "hint");
    activity.id = "write-status"; activity.setAttribute("role", "status");
    section.append(activity);
    el("review").append(section);
    return section;
}

function showSummary(item) {
    const {action, ...details} = item;
    const state = displayState(item);
    const key = JSON.stringify([details, state, selectedDetails, selectedDetails === undefined]);
    if (summaryKey === key) return;
    const focused = el("review").contains(document.activeElement) && document.activeElement;
    const expanded = el("review").querySelector(".technical")?.open;
    const requestExpanded = el("selected-request")?.open;
    generationOpen = el("generation-params")?.open ?? generationOpen;
    if (snapshot) clearReview();
    else el("review").replaceChildren();
    summaryKey = key;
    const job = Boolean(item.job_id), prepared = item.state === "CONSENT_REQUIRED";
    if (!previewKey) emptyStage("Предпросмотр", prepared ? "Выберите план снова, чтобы прочитать актуальный снимок." :
        "Читаем доступные в этой сессии кадры.");
    const heading = selectedDetails ? {...item, source_thread:selectedDetails.source_thread} :
        prepared ? item : null;
    addTitle(heading ? taskName(heading) : "Задание XField", state, heading);
    if (selectedDetails) {
        if (typeof selectedDetails.body.prompt === "string") el("review").append(instruction(selectedDetails));
        const raw = fullRequest(selectedDetails, selectedDetails.files, "selected-request");
        raw.open = Boolean(requestExpanded);
        el("review").append(previewRefs, ...snapshotParams(selectedDetails, item.operation), raw);
    } else if (!prepared) {
        el("review").append(previewRefs, params([["Модель", item.model_id]]), node("p", "hint",
            selectedDetails === undefined ? "Читаем снимок запроса." : "Снимок запроса недоступен в этой сессии."));
    }
    const info = technical(item); info.open = Boolean(expanded);
    el("review").append(info);
    const section = decision(item);
    if (item.message) section.append(node("p", "", item.message));
    if (item.next_action) section.append(node("p", "hint", item.next_action));
    if (!job && !prepared) {
        const revoke = button("Отозвать согласие", () => {
            const token = waiting.get(item.plan_id);
            const action = {type:"revoke", action:token};
            if (!token || !send(action, item.plan_id)) reportUnsent([action, item.plan_id], socket?.readyState !== WebSocket.OPEN);
        }, "secondary", "revoke");
        section.append(revoke);
    }
    updateActions();
    if (focused) ((focused.isConnected ? focused : el(focused.id)) ?? el("review").querySelector(focused.localName === "summary" ? ".technical summary" :
        focused.localName === "a" ? "a.task-source" : "#review-title") ?? el("review-title")).focus({preventScroll:true});
}

async function show(data) {
    if (selected !== data.plan_id) return;
    const restore = focusInCard();
    clearReview(); snapshot = data = {...data, policyRevision:policy?.revision, preview:"loading",
        deadline:Math.min(data.expires_at, data.price.expires_at) * 1000};
    available = data.available;
    if (data.blocked === "BUDGET_LIMIT" || overBudget(data.amount)) setBudgetCheck(data.plan_id, true);
    else if (!data.blocked) setBudgetCheck(data.plan_id, false);
    const {policyRevision, deadline, blocked, plan_id, amount: estimate} = data;
    reviewedPlans.set(data.plan_id, {policyRevision, deadline, blocked, plan_id, amount:estimate});
    addTitle(operations[data.operation] ?? data.operation, data.blocked ?? "CONSENT_REQUIRED", data, true);
    const container = el("review");
    if (typeof data.body.prompt === "string") container.append(instruction(data));
    const refs = referenceSection(data.references, 0);
    const imageChecks = [...refs.querySelectorAll("img")].map(img => img.decode());
    if (imageChecks.length) container.append(refs);
    showInputs(data.references);
    if (!imageChecks.length) emptyStage("Без исходных изображений", "Проверьте инструкцию и параметры запроса в карточке.");
    container.append(...snapshotParams(data, data.operation), technical(data));
    const section = decision(data);
    const local = node("p", "hint"); local.id = "review-budget"; section.append(local);
    const note = node("p", "hint");
    note.id = "approval-status"; note.setAttribute("role", "status"); section.append(note);
    const decide = allow => {
        if (snapshot !== data || obsolete.has(reviewBlock(data, data.amount)) || (allow && approvalState(data)[0])) return;
        send({type:"decide", action:data.action, allow}, data.plan_id);
    };
    const label = `Разрешить один раз за ${amount(data)}`;
    const yes = fd ? familyMarkup(fd.action(label)).firstElementChild : button(label, null, "primary");
    yes.id = "allow"; yes.onclick = () => decide(true);
    const no = button("Отклонить", () => decide(false), "secondary", "deny");
    section.append(yes, no);
    container.append(node("details", "request tariff", node("summary", "", "Расчёт тарифа"),
        node("p", "hint", `Ставка ${decimal(data.price.rate)} за ${data.price.unit === "second" ? "секунду" : "запрос"} × ${data.price.quantity}; ` +
            `округление вверх до сотых. Источник тарифа: ${data.price.source}. Оценка действует до ${at(data.deadline / 1000)}. ` +
            "Списание может отличаться от оценки.")));
    const raw = fullRequest(data, data.references, "review-request");
    raw.querySelector("pre").id = "request-body";
    container.append(raw);
    updateActions();
    if (restore) el("review-title").focus();
    expiryTimer = setTimeout(updateActions, Math.max(0, data.deadline - Date.now()));
    try {
        await Promise.all(imageChecks);
        if (!reviewFresh(data)) return;
        data.preview = "ready";
    } catch {
        if (!reviewFresh(data)) return;
        const restoreStage = stage.contains(document.activeElement);
        showInputs([]);
        emptyStage("Превью недоступно", "Отклонить план можно. Разрешение выключено.");
        data.preview = "failed";
        for (const pick of refs.querySelectorAll("button")) pick.disabled = true;
        if (restoreStage) el("review-title").focus();
    }
    updateActions();
}

function reportUnsent([message, planId], reconnect) {
    if (!writes[message.type]) return;
    const when = reconnect ? "После восстановления" : "После обновления";
    notice(`${writes[message.type]} ${when} ` +
        (planId ? `сверьте план ${planId} в очереди или заданиях.` : "сверьте лимиты."));
}

function disconnect() {
    if (keyWriting()) keyUncertain = true;
    const uncertain = Boolean(priorityRevoke) || Object.hasOwn(writes, pending);
    const uncertainPlan = priorityRevoke ? priorityRevoke.planId : pendingPlan;
    authorized = false;
    el("read-status").textContent = !uncertain && pending && el("catalog-only").hidden ? "Чтение прервано. Очередь обновится после восстановления связи." : "";
    if (uncertain) lostReply(uncertainPlan);
    else if (queued) reportUnsent(queued, true);
    const hadFocus = document.activeElement !== document.body;
    const editing = el("settings").open;
    if (editing) settingsUncertain ||= pending === "save_policy";
    privateVisible(false, true); el("reconnect").hidden = !(opening || tabState.resume);
    clearCatalog();
    clearReview();
    for (const id of ["plans", "waiting", "jobs", "recent", "budget-totals", "budget-breakdown", "profile-mode", "profile-pause",
        "profile-budget", "profile-slots", "settings-status"]) el(id).replaceChildren();
    pending = pendingPlan = queued = policy = policyAction = available = listing = undefined;
    priorityRevoke = refreshAfterRevoke = undefined;
    selectionVersion++;
    items.clear(); waiting.clear(); reviewedPlans.clear();
    if (editing) {
        el("settings-status").textContent = settingsUncertain ? "Ответ на сохранение потерян. Закройте и откройте окно, чтобы сверить текущие лимиты." :
            "Связь прервана. Черновик сохранён в этом окне.";
        updateActions();
    } else if (hadFocus && !el("reconnect").hidden) el("reconnect").focus();
}

function connect() {
    clearTimeout(retryTimer);
    if (socket || terminalConnection) return;
    if (!storageOK || !(opening || tabState.resume)) {
        el("connection").textContent = !storageOK ? "Хранилище вкладки недоступно. Разрешите его и откройте панель из трея XField." :
            "Доступ к очереди закрыт. Выберите «Открыть панель» в трее XField.";
        return;
    }
    el("reconnect").hidden = true;
    const channel = socket = new WebSocket(`ws://${location.host}/channel`);
    let denied = false, restorePlan;
    channel.onopen = () => {
        if (channel !== socket) return;
        if (opening) {
            const token = opening;
            opening = undefined; // Never send the one-use opening again, even if its reply is lost.
            channel.send(JSON.stringify({type:"open", token}));
        } else channel.send(JSON.stringify({type:"resume", token:tabState.resume}));
    };
    channel.onmessage = ({data:raw}) => {
        if (channel !== socket || channel.readyState !== WebSocket.OPEN) return;
        const data = JSON.parse(raw);
        if (!authorized) {
            if (data.type === "ready") {
                if (data.resume) { tabState.resume = data.resume; storageOK = saveTab(); }
                if (storageOK && tabState.resume) {
                    authorized = true; retryDelay = 1200;
                    restorePlan = selected;
                    send({type:"view"});
                    return;
                }
            }
            denied = true;
            tabState = {};
            try { sessionStorage.removeItem(storageKey); } catch { storageOK = false; }
            selected = undefined;
            channel.close();
            return;
        }
        if (Object.hasOwn(data, "revoke_id")) {
            if (!priorityRevoke || data.revoke_id !== priorityRevoke.id || !["receipt", "error"].includes(data.type)) return;
            const {planId} = priorityRevoke;
            priorityRevoke = undefined;
            if (data.state === "REVOKED" || data.state === "STALE_ACTION") waiting.delete(planId);
            const outcome = `План ${planId}: ${outcomes[data.state] ?? data.state}`;
            delete tabState.inFlight; notice(outcome);
            if (selected === planId) {
                selectionVersion++;  // A preview already on the wire must not restore this card's frames.
                emptyCard("Сверяем очередь", outcome);
            }
            refreshAfterRevoke = Boolean(pending);
            if (!pending) send({type:"view"});
            updateActions();
            return;
        }
        const request = pending, planId = pendingPlan, version = pendingVersion;
        pending = pendingPlan = undefined;
        if (request === "save_key" || request === "delete_key") {
            keyReply(data);
        } else if (request === "catalog" || request === "catalog_status") {
            showCatalog(data.type === "catalog" ? data : {state:"error"});
        } else if (data.type === "view") {
            if (!refreshAfterRevoke) { // This poll began before the revoke receipt; request a fresh one below.
                view(data);
                const restore = items.get(restorePlan);
                // A reconnect may only read a current snapshot. A disputed write or
                // a known budget block requires the owner's explicit selection.
                if (restorePlan && selected === restorePlan && restore?.state === "CONSENT_REQUIRED" &&
                    restore.expires_at * 1000 > Date.now() && !budgetChecks.has(restorePlan) &&
                    tabState.uncertainPlan !== null && tabState.uncertainPlan !== restorePlan) {
                    send({type:"review", plan_id:restorePlan}, restorePlan);
                }
                restorePlan = undefined;
            }
        }
        else if (data.type === "review" && request === "review" && planId === data.plan_id && version === selectionVersion) show(data);
        else if (data.type === "preview" && request === "preview" && planId === data.plan_id) showPreview(data, version);
        else if (data.type === "error" && reads.has(request)) {
            if (request === "preview") {
                if (selected === planId && version === selectionVersion && items.has(planId)) {
                    selectedDetails = null;
                    clearPreview();
                    showSummary(items.get(planId));
                    previewNotice("Кадры недоступны в этой сессии.");
                }
            } else if (request === "view") {
                el("read-status").textContent = `Не удалось прочитать очередь: ${data.state}.`;
                const focused = document.activeElement.closest("#private, dialog, .bar");
                clearCatalog();
                clearReview(); privateVisible(false, true);
                policyAction = undefined;
                if (el("settings").open && !settingsUncertain) {
                    el("settings-status").textContent = "Лимиты не удалось сверить. Черновик сохранён в этом окне.";
                } else if (focused && !el("settings").open) el("read-status").focus();
                if (queued && socket.readyState === WebSocket.OPEN) {
                    reportUnsent(queued, false);
                    queued = undefined;
                }
            } else if (selected === planId && version === selectionVersion) {
                el("read-status").textContent = `Не удалось прочитать снимок: ${data.state}.`;
                emptyCard("Снимок недоступен", outcomes[data.state] ?? "Проверьте очередь и выберите актуальный план.");
            }
        } else if (data.type === "receipt" || data.type === "error") {
            const message = request === "save_policy" && data.state === "INVALID_POLICY" &&
                data.message === "Валюту действующего финансового журнала нельзя менять."
                ? "Валюту нельзя менять, если в финансовом журнале уже есть задания. Верните прежнюю валюту, чтобы сохранить другие изменения."
                : outcomes[data.state] ?? (request === "save_policy" ? "Не удалось сохранить лимиты. Сверьте настройки и попробуйте снова." : data.state);
            const outcome = planId ? `План ${planId}: ${message}` : message;
            if (Object.hasOwn(writes, request)) delete tabState.inFlight;
            notice(outcome);
            if (request === "save_policy" && el("settings").open) el("settings-status").textContent = settingsProblem = outcome;
            if (planId && selected === planId) emptyCard("Сверяем очередь", outcome);
            if (data.state === "POLICY_SAVED") {
                revision = policyAction = undefined;
                if (el("settings").open) el("settings").close();
                if (snapshot) emptyCard("Лимиты изменились", "Проверьте очередь и подготовьте новый план.");
            }
        }
        if (queued && socket.readyState === WebSocket.OPEN) {
            const click = queued;
            queued = undefined;
            const [message, id] = click;
            if (message.type === "decide" && (!snapshot || snapshot.action !== message.action ||
                obsolete.has(reviewBlock(snapshot, snapshot.amount)) || (message.allow && approvalState(snapshot)[0]))) {
                reportUnsent(click, false);
            } else if (!reads.has(message.type) || (selected === id &&
                (items.get(id)?.state === "CONSENT_REQUIRED") === (message.type === "review") && items.has(id))) send(...click);
        }
        if (!pending && (refreshAfterRevoke || data.type === "receipt" || (data.type === "error" && obsolete.has(data.state)))) {
            refreshAfterRevoke = undefined;
            send({type:"view"});
        }
        if (!pending && data.type === "view") readPreview();
        if (deferredCatalog) requestCatalog(deferredCatalog);
        updateActions();
    };
    channel.onclose = ({code}) => {
        if (channel !== socket) return;
        socket = undefined;
        disconnect();
        if (code === 1001) {
            terminalConnection = true;
            el("settings").close();
            tabState = {};
            try { sessionStorage.removeItem(storageKey); } catch { /* Private view already cleared. */ }
            el("reconnect").hidden = true;
            el("connection").textContent = "Сеанс завершён. Откройте панель из трея XField для нового сеанса.";
        } else if (denied) {
            terminalConnection = true;
            el("settings").close();
            el("connection").textContent = "Доступ отклонён. Ссылка недействительна или сеанс завершён. Откройте панель из трея XField.";
        } else if (opening || tabState.resume) {
            el("connection").textContent = "Связь прервана. Восстанавливаем подключение.";
            retryTimer = setTimeout(connect, retryDelay);
            retryDelay = Math.min(10000, retryDelay * 2);
        } else {
            el("connection").textContent = "Не удалось открыть доступ. Откройте панель заново из трея XField.";
        }
    };
}

el("reconnect").onclick = connect;
el("id-search").onsubmit = event => {
    event.preventDefault();
    const id = el("lookup-id").value.trim();
    const item = [...items.values()].find(row => row.plan_id === id || row.job_id === id);
    el("id-search-status").textContent = item ? `Найдено: ${taskName(item)}.` : "В этой очереди нет точного совпадения.";
    if (item) select(item.plan_id);
};

function loadPolicy() {
    if (!policy) return;
    for (const [name, input] of Object.entries(inputs)) {
        if (input.type === "checkbox") input.checked = policy[name];
        else input.value = sliders[name] ? money(policy[name]) : policy[name];
    }
    draftBase = policy;
    revision = policy.revision;
}

function validateDraft(locked) {
    const values = {};
    const advancedErrors = [];
    let valid = true;
    for (const [name, input] of Object.entries(inputs)) {
        input.disabled = locked;
        const text = input.value.trim(), slider = sliders[name];
        let value = text, error = "";
        if (slider) {
            const unit = inputs.currency.value.trim().toUpperCase();
            input.nextElementSibling.textContent = /^[A-Z]{3}$/.test(unit) ? unit : "";
            const match = /^(\d{1,10})(?:[.,](\d{1,2}))?$/.exec(text);
            if (!match) error = "Введите сумму, не более двух знаков после запятой.";
            else {
                value = Number(match[1]) * 100 + Number((match[2] ?? "").padEnd(2, "0"));
                if (name === "daily" && inputs.enabled.checked && value === 0) error = "Для новых отправок укажите предел больше нуля.";
                const base = Math.max(moneyScale[name], draftBase[name]);
                if (value > Number(slider.max) || document.activeElement !== slider) {
                    slider.max = Math.min(maxMoney, Math.max(base, Math.ceil(value / base) * base));
                }
                slider.value = value;
                fills[name].max = Number(slider.max);
                fills[name].value = value;
                slider.setAttribute("aria-valuetext", `${money(value)} ${unit}`);
            }
            slider.disabled = locked || !match;
        } else if (input.type === "checkbox") value = input.checked;
        else if (name === "currency") {
            value = text.toUpperCase();
            if ((value || inputs.enabled.checked) && !/^[A-Z]{3}$/.test(value)) error = "Введите три буквы, например USD.";
        } else if (name === "slots") {
            value = Number(text);
            if (inputs.enabled.checked && value === 0) error = "Для новых отправок выберите от 1 до 4 мест.";
        } else if (name === "wait") {
            value = Number(text);
            if (!/^\d{1,4}$/.test(text) || value < 2 || value > 3600) error = "Введите от 2 до 3600 секунд.";
        }
        if (errors[name].textContent !== error) errors[name].textContent = error;
        input.setAttribute("aria-invalid", String(Boolean(error)));
        if (error && el("advanced-fields").contains(input)) advancedErrors.push(fields[name].toLowerCase());
        valid &&= !error;
        if (value !== draftBase?.[name]) values[name] = value;
    }
    const hint = !el("advanced-settings").open && advancedErrors.length ?
        `Проверьте дополнительные настройки: ${advancedErrors.join(", ")}.` : "";
    if (el("advanced-error").textContent !== hint) el("advanced-error").textContent = hint;
    draftChanges = valid && Object.keys(values).length ? values : undefined;
}

el("settings-open").onclick = () => {
    if (el("settings").open || settingsWriting()) return;
    loadPolicy();
    settingsUncertain = false;
    settingsProblem = "";
    el("settings-status").textContent = policyAction ? "" : "Дождитесь обновления лимитов из журнала.";
    el("settings").showModal();
    updateActions();
};
el("settings-close").onclick = () => el("settings").close();
el("settings").addEventListener("cancel", event => { if (settingsWriting()) event.preventDefault(); });
el("advanced-settings").ontoggle = () => { if (el("settings").open) updateActions(); };
el("save").onclick = () => {
    if (el("save").disabled || !el("settings").open) return;
    send({type:"save_policy", action:policyAction, values:draftChanges});
};

const drawer = el("queue-drawer"), stageDialog = el("stage-dialog"), stage = el("stage"), canvas = el("canvas");
const queue = el("queue"), expand = el("expand-stage"), split = el("split");
const frames = [...canvas.querySelectorAll("img")];
let references = [], resultFrame, canCompare, mode, inputIndex, zoom, angle, panX, panY, drag;

if (fd) {
    const head = familyMarkup(fd.header("xfield", {menu:"Очередь"})).firstElementChild;
    const menu = el("queue-menu"), settings = el("settings-open");
    menu.replaceChildren(...icon("Menu"));
    menu.setAttribute("aria-label", "Очередь");
    menu.dataset.fd = "menu";
    head.querySelector('[data-fd="menu"]').replaceWith(menu);
    settings.dataset.fd = "demo";
    head.querySelector('[data-fd="demo"]').replaceWith(settings);
    el("catalog-open").dataset.fd = "demo";
    settings.before(el("profile"), el("catalog-open"));
    document.querySelector(".bar").replaceChildren(head);

    function familyControls(markup, ids) {
        const replacement = familyMarkup(markup).firstElementChild;
        [...replacement.children].forEach((control, i) => {
            control.id = ids[i];
            const previous = el(ids[i]);
            if (previous?.hasAttribute("aria-label")) control.setAttribute("aria-label", previous.getAttribute("aria-label"));
        });
        return replacement;
    }
    function adopt(group, markup, ids) {
        const replacement = familyControls(markup, ids);
        replacement.id = group.id;
        replacement.hidden = group.hidden;
        group.replaceWith(replacement);
    }
    adopt(el("result-views"), fd.segments(["Исходник", "Результат", "Сравнить"], 0, "Кадр", "view"),
        ["single-button", "result-button", "compare-button"]);
    adopt(el("compare-modes"), fd.comparison(), ["wipe-button", "pair-button"]);
    const tools = document.querySelector(".view-tools");
    const rotate = el("rotate");
    rotate.replaceChildren(...icon("RotateCw"));
    rotate.classList.add("fd-icon"); rotate.dataset.fd = "rotate";
    const actual = el("actual-size"); actual.dataset.fd = "actual";
    const extra = node("div", "view-extra", actual, rotate);
    const zoomGroup = familyControls(fd.zoom(100), ["zoom-out", "scale-value", "zoom-in", "fit-size"]);
    tools.replaceChildren(zoomGroup, extra);
    expand.replaceChildren(...icon("Maximize"));
    expand.className = "fd-icon";
    expand.dataset.fd = "expand";
}

el("queue-menu").onclick = () => {
    drawer.append(queue);
    drawer.showModal();
    el("queue-close").focus();
};
function closeDrawer(restore = true) {
    if (!drawer.open) return;
    drawer.close();
    el("queue-slot").append(queue);
    if (restore) el("queue-menu").focus();
}
el("queue-close").onclick = () => closeDrawer();
drawer.oncancel = event => { event.preventDefault(); closeDrawer(); };
drawer.onclick = event => { if (event.target === drawer && event.clientX > drawer.getBoundingClientRect().right) closeDrawer(); };
narrow.onchange = () => {
    if (!narrow.matches && drawer.open) { closeDrawer(false); el("queue-title").focus(); }
    else if (narrow.matches && queue.contains(document.activeElement)) el("queue-menu").focus();
};

function closeStage(restore = true) {
    if (!stageDialog.open) return;
    stageDialog.close();
    el("stage-slot").append(stage);
    expand.setAttribute("aria-label", "Развернуть просмотр");
    expand.setAttribute("aria-haspopup", "dialog");
    expand.replaceChildren(...(fd ? icon("Maximize") : ["⛶"]));
    if (restore) expand.focus();
}
expand.onclick = () => {
    if (stageDialog.open) { closeStage(); return; }
    stageDialog.append(stage);
    stageDialog.showModal();
    expand.setAttribute("aria-label", "Свернуть просмотр");
    expand.removeAttribute("aria-haspopup");
    expand.replaceChildren(...(fd ? icon("Minimize") : ["×"]));
    expand.focus();
};
stageDialog.oncancel = event => { event.preventDefault(); closeStage(); };

function showInputs(refs, result = null, compare = false) {
    references = refs;
    resultFrame = result; canCompare = compare;
    el("viewer").hidden = el("expand-stage").hidden = !refs.length && !result;
    el("stage-empty").hidden = !el("viewer").hidden;
    inputIndex = 0; split.value = "50";
    if (refs.length) showMode("single", 0);
    else if (result) showMode("result", 0);
    else {
        mode = "single";
        el("compare-modes").hidden = el("result-views").hidden = split.hidden = el("split-line").hidden = true;
        closeStage(false);
        for (const img of frames) { img.removeAttribute("src"); img.alt = ""; }
        for (const id of ["caption-first", "caption-second"]) el(id).textContent = el(id).title = "";
        el("scale-value").textContent = "";
    }
}

function showMode(next, index = inputIndex) {
    if (next === "single" ? !references[index] : next === "result" ? !resultFrame : !canCompare) return;
    zoom = undefined; angle = panX = panY = 0;
    renderMode(next, index);
}

function renderMode(next, index) {
    const focused = document.activeElement;
    mode = next; inputIndex = index;
    const compare = mode === "wipe" || mode === "pair";
    canvas.className = mode === "result" ? "single" : mode;
    frames[1].parentElement.hidden = !compare;
    [mode === "result" ? resultFrame : references[inputIndex], compare ? resultFrame : null].forEach((ref, frame) => {
        const img = frames[frame], cap = el(frame ? "caption-second" : "caption-first");
        if (ref) {
            if (img.getAttribute("src") !== ref.preview) img.src = ref.preview;
            img.alt = ref === resultFrame ? "Результат" : ref.name;
            cap.textContent = compare && !frame ? "Исходник" : img.alt;
            cap.title = img.alt;
            cap.hidden = false;
        } else {
            img.removeAttribute("src"); img.alt = ""; cap.textContent = cap.title = ""; cap.hidden = true;
        }
    });
    el("result-views").hidden = !resultFrame || !references.length;
    el("compare-button").hidden = !canCompare;
    el("compare-modes").hidden = !compare;
    for (const key of ["single", "result", "compare", "pair", "wipe"]) {
        el(`${key}-button`).setAttribute("aria-pressed", String(key === "compare" ? compare : mode === key));
    }
    split.hidden = el("split-line").hidden = mode !== "wipe";
    updateSplit();
    for (const [i, pick] of [...document.querySelectorAll(".ref-list button")].entries()) {
        pick.setAttribute("aria-pressed", String(mode === "single" && inputIndex === i));
    }
    if (stage.contains(focused) && !focused.checkVisibility()) canvas.focus({preventScroll:true});
    scale();
}
function updateSplit() { canvas.style.setProperty("--split", `${split.value}%`); }
split.oninput = updateSplit;
for (const key of ["single", "result", "compare", "wipe", "pair"]) {
    el(`${key}-button`).onclick = () => {
        const b = el(`${key}-button`);
        if (!b.checkVisibility()) return;
        showMode(key === "compare" ? "wipe" : key);
        b.focus();
    };
}

const clamp = (value, min, max) => Math.max(min, Math.min(max, value));
function scale() {
    if (el("viewer").hidden || !frames[0].naturalWidth || !canvas.clientWidth) return;
    const visible = mode === "wipe" || mode === "pair" ? frames : [frames[0]];
    let firstRatio;
    for (const img of visible) {
        if (!img.naturalWidth) continue;
        const box = img.parentElement;
        const {width: outerWidth, height} = box.getBoundingClientRect();
        const width = outerWidth - parseFloat(getComputedStyle(box).borderLeftWidth);
        const w = img.naturalWidth, h = img.naturalHeight;
        const [rw, rh] = angle % 180 ? [h, w] : [w, h];
        const ratio = zoom ?? Math.min(width / rw, height / rh);
        firstRatio ??= ratio;
        const maxX = Math.max(0, (rw * ratio - width) / 2);
        const maxY = Math.max(0, (rh * ratio - height) / 2);
        img.style.width = `${w * ratio}px`; img.style.height = `${h * ratio}px`;
        img.style.setProperty("--pan-x", `${panX * maxX}px`);
        img.style.setProperty("--pan-y", `${panY * maxY}px`);
        img.style.setProperty("--angle", `${angle}deg`);
    }
    el("scale-value").textContent = `${Math.round(firstRatio * 100)}%`;
    return firstRatio;
}
new ResizeObserver(scale).observe(canvas);
for (const img of frames) img.onload = scale;
el("zoom-out").onclick = () => { zoom = Math.max(0.05, (scale() || 1) / 1.25); scale(); };
el("zoom-in").onclick = () => { const ratio = scale() || 1; zoom = Math.min(Math.max(8, ratio), ratio * 1.25); scale(); };
el("fit-size").onclick = () => { zoom = undefined; panX = panY = 0; scale(); };
el("actual-size").onclick = () => { zoom = 1; panX = panY = 0; scale(); };
el("rotate").onclick = () => { angle = (angle + 90) % 360; scale(); };
function pan(x, y) { panX = clamp(x, -1, 1); panY = clamp(y, -1, 1); scale(); }
canvas.onpointerdown = event => {
    if (event.target === split || event.button !== 0) return;
    drag = [event.clientX, event.clientY, panX, panY];
    canvas.setPointerCapture(event.pointerId);
};
canvas.onpointermove = event => {
    if (drag && canvas.hasPointerCapture(event.pointerId)) {
        pan(drag[2] + (event.clientX - drag[0]) / 150, drag[3] + (event.clientY - drag[1]) / 150);
    }
};
canvas.onlostpointercapture = () => { drag = undefined; };
canvas.onkeydown = event => {
    if (event.target !== canvas || !["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"].includes(event.key)) return;
    event.preventDefault();
    pan(panX + ({ArrowLeft:-0.12, ArrowRight:0.12}[event.key] ?? 0), panY + ({ArrowUp:-0.12, ArrowDown:0.12}[event.key] ?? 0));
};

window.addEventListener("pagehide", () => {
    clearTimeout(retryTimer);
    const channel = socket;
    socket = undefined;
    if (channel) { disconnect(); channel.close(); }
});
window.addEventListener("pageshow", event => {if (event.persisted) connect();});
document.addEventListener("visibilitychange", () => {if (!document.hidden) connect();});
setInterval(() => {
    // Keep an editor or deletion confirmation on the revision the owner saw.
    const idle = keyMode === "summary" || (catalogConnection?.state === "empty" &&
        !el("key-input").value && !el("key-form").contains(document.activeElement));
    if (el("catalog-only").hidden || (idle && el("catalog-status").dataset.state !== "pending")) send({type:"view"});
}, 1200);
if (tabState.inFlight) lostReply(tabState.inFlight.planId);
else if (tabState.notice) el("notice").textContent = tabState.notice;
connect();
