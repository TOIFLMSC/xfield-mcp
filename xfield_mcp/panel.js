"use strict";
const el = id => document.getElementById(id);
const fields = {enabled:"Разрешить новые отправки", paused:"Пауза", daily:"Сутки", create:"Создание", edit:"Правка",
    video:"Видео", currency:"Валюта", slots:"Слоты", wait:"Цикл статуса, с"};
const inputs = {};
let socket, pending, pendingPlan, queued, revision, settingsAction, activePlan, listing;
const at = seconds => new Date(seconds * 1000).toLocaleString();
const money = units => (units / 100).toFixed(2);
const writes = {decide:"Решение не отправлено.", revoke:"Отзыв не отправлен.", save_policy:"Лимиты не отправлены."};
const outcomes = {CONFIRMED:"Разрешено один раз. Только исходная сессия может вызвать submit.",
    REJECTED:"План отклонён.", REVOKED:"Согласие отозвано.", POLICY_SAVED:"Лимиты сохранены.",
    ALREADY_DECIDED:"Решение уже принято. Проверьте очередь. Отзыв выполняется отдельно.",
    STALE_ACTION:"Действие устарело. Проверьте текущее состояние.",
    POLICY_CHANGED:"Лимиты изменились. Проверьте текущую версию и обновите план."};

for (const [name, title] of Object.entries(fields)) {
    const label = document.createElement("label"), input = document.createElement("input"), row = document.createElement("p");
    input.type = name === "currency" ? "text" : (["enabled", "paused"].includes(name) ? "checkbox" : "number");
    input.setAttribute("autocomplete", "off");
    label.append(title + " ", input); row.append(label); el("fields").append(row); inputs[name] = input;
}

function send(message, planId) {
    if (socket?.readyState !== WebSocket.OPEN) return false;
    if (pending) {
        if (pending !== "view" || queued || message.type === "view") return false;
        queued = [message, planId]; // One fresh click can wait behind a read; never replay a write.
        return true;
    }
    pending = message.type;
    pendingPlan = planId;
    socket.send(JSON.stringify(message));
    return true;
}

function button(text, click) {
    const b = document.createElement("button");
    b.type = "button"; b.textContent = text; b.onclick = click;
    return b;
}

function rows(id, items, cells) {
    const target = el(id);
    target.replaceChildren(...items.map(item => {
        const li = document.createElement("li"); li.append(...cells(item)); return li;
    }));
}

function view(data) {
    el("read-status").textContent = "";
    el("connection").textContent = `Вкладка привязана. ${data.mode === "simulate" ? "Имитация" : "Рабочий профиль"}.`;
    el("private").hidden = false;
    const b = data.budget;
    el("budget").textContent = `Локальный остаток: ${money(b.available)} ${b.currency}; факт ${money(b.fact)}, оценка ${money(b.estimate)}, ` +
        `резерв ${money(b.reserved)}, неизвестно ${money(b.uncertain)}. Занято ${b.active}/${data.effective_slots}.`;
    const key = JSON.stringify([data.plans, data.waiting.map(({action, ...row}) => row), data.jobs]);
    if (listing !== key) {
        listing = key;
        rows("plans", data.plans, p => [button(`Проверить ${p.model_id} · ${p.amount} ${p.currency} · план ${p.plan_id}`,
            () => send({type:"review", plan_id:p.plan_id}))]);
        rows("waiting", data.waiting, p => [`${p.model_id} · ${p.state} · план ${p.plan_id} `,
            button("Отозвать согласие", () => send({type:"revoke", action:waiting.get(p.plan_id)}, p.plan_id))]);
        rows("jobs", data.jobs, j => [`${j.model_id} · ${j.state} · план ${j.plan_id} · задание ${j.job_id}`,
            j.next_action ? ` — ${j.next_action}` : ""]);
    }
    waiting = new Map(data.waiting.map(p => [p.plan_id, p.action]));
    if (activePlan && !data.plans.some(p => p.plan_id === activePlan)) clearReview();
    if (revision === undefined || (!el("settings").open && revision !== data.policy.revision)) {
        for (const [name, input] of Object.entries(inputs)) {
            if (input.type === "checkbox") input.checked = data.policy[name];
            else input.value = data.policy[name];
        }
        revision = data.policy.revision;
    }
    settingsAction = revision === data.policy.revision ? data.policy_action : undefined;
    el("save").disabled = !settingsAction;
    if (!settingsAction && el("settings").open) el("notice").textContent = "Лимиты изменились в другом окне. Закройте и откройте раздел для сверки.";
}

let waiting = new Map();
function clearReview() { activePlan = undefined; el("review").replaceChildren(); }

async function show(data) {
    clearReview(); activePlan = data.plan_id;
    const container = el("review"), header = document.createElement("h3"), text = document.createElement("pre");
    header.textContent = `${data.operation} · ${data.model_id} · план ${data.plan_id}`;
    text.textContent = JSON.stringify(data.body, null, 2);
    text.style.whiteSpace = "pre-wrap"; text.style.overflowWrap = "anywhere";
    const note = document.createElement("p");
    note.textContent = `Оценка ${data.amount} ${data.currency} (списание может отличаться), потолок ${data.ceiling}, ` +
        `остаток ${money(data.available)}, результатов ${data.count}, срок ${at(data.expires_at)}. ` +
        `Ставка ${data.price.rate} за ${data.price.unit === "second" ? "секунду" : "запрос"} × ${data.price.quantity}; округление вверх до сотых. ` +
        `Источник тарифа: ${data.price.source}; действует до ${at(data.price.expires_at)}. ` +
        `Seed: ${data.body.seed ?? "авто"}. ${data.blocked ?? ""}`;
    const imageChecks = [];
    container.append(header, note, text);
    for (const ref of data.references) {
        const fig = document.createElement("figure"), img = document.createElement("img"), cap = document.createElement("figcaption");
        img.alt = ref.name; img.src = ref.preview; img.style.maxWidth = "100%";
        cap.textContent = `${ref.name} · ${ref.width} × ${ref.height}`;
        fig.append(img, cap); container.append(fig); imageChecks.push(img.decode());
    }
    const decide = allow => {
        if (send({type:"decide", action:data.action, allow}, data.plan_id)) { yes.disabled = true; no.disabled = true; }
    };
    const yes = button("Разрешить", () => decide(true)), no = button("Отклонить", () => decide(false));
    yes.disabled = true; container.append(yes, no);
    try {
        await Promise.all(imageChecks);
        if (yes.isConnected && !data.blocked && Date.now() / 1000 < data.expires_at) {
            yes.disabled = false;
            setTimeout(() => {yes.disabled = true;}, Math.max(0, data.expires_at * 1000 - Date.now()));
        }
    } catch { note.append(" Превью недоступно. Разрешение выключено."); }
}

function reportUnsent([message, planId], reconnect) {
    if (!writes[message.type]) return;
    const when = reconnect ? "После привязки" : "После обновления";
    el("notice").textContent = `${writes[message.type]} ${when} ` +
        (planId ? `сверьте план ${planId} в очереди или заданиях.` : "сверьте лимиты.");
}

function disconnect() {
    const uncertain = Object.hasOwn(writes, pending);
    el("connection").textContent = "Канал закрыт. Для новой связи нужна привязка в Windows.";
    el("read-status").textContent = !uncertain && pending ? "Чтение прервано. Данные можно перечитать после привязки." : "";
    if (uncertain) el("notice").textContent = "Ответ потерян. Действие могло сохраниться, а исходный сеанс мог отправить запрос. " +
        (pendingPlan ? `После привязки найдите план ${pendingPlan} в очереди или заданиях. ` : "После привязки проверьте лимиты. ") +
        "Не повторяйте действие вслепую.";
    else if (queued) reportUnsent(queued, true);
    el("private").hidden = true; el("reconnect").hidden = false;
    clearReview();
    for (const id of ["plans", "waiting", "jobs", "budget"]) el(id).replaceChildren();
    for (const input of Object.values(inputs)) { input.value = ""; input.checked = false; }
    pending = pendingPlan = queued = revision = listing = settingsAction = undefined; waiting.clear();
}

function connect() {
    el("reconnect").hidden = true;
    socket = new WebSocket(`ws://${location.host}/channel`);
    socket.onmessage = ({data:raw}) => {
        const data = JSON.parse(raw);
        const request = pending;
        pending = pendingPlan = undefined;
        if (data.type === "challenge") {
            el("connection").textContent = `Сеанс ${data.session}. Код ${data.code}. Введите его в окне Windows из трея за ${data.ttl} с.`;
        } else if (data.type === "view") view(data);
        else if (data.type === "review") show(data);
        else if (data.type === "error" && ["view", "review"].includes(request)) {
            clearReview();
            el("read-status").textContent = `Не удалось прочитать ${request === "view" ? "очередь" : "снимок"}: ${data.state}.`;
            if (request === "view") {
                el("private").hidden = true;
                // Only an unsent revocation can proceed on its original action token.
                if (queued && queued[0].type !== "revoke" && socket.readyState === WebSocket.OPEN) {
                    reportUnsent(queued, false);
                    queued = undefined;
                }
            }
        } else if (data.type === "receipt" || data.type === "error") {
            clearReview(); el("notice").textContent = outcomes[data.state] ?? data.state;
            if (data.state === "POLICY_SAVED") revision = undefined;
            if (data.type === "receipt") send({type:"view"});
        }
        if (queued && socket.readyState === WebSocket.OPEN) {
            const click = queued;
            queued = undefined;
            send(...click);
        }
    };
    socket.onclose = disconnect;
}

el("reconnect").onclick = connect;
el("save").onclick = () => {
    if (!settingsAction || !el("settings").open) return;
    const values = Object.fromEntries(Object.entries(inputs).map(([k, v]) => [k,
        v.type === "checkbox" ? v.checked : v.type === "number" ? v.valueAsNumber : v.value.trim().toUpperCase()]));
    send({type:"save_policy", action:settingsAction, values});
};
window.addEventListener("pagehide", () => {socket?.close(); disconnect();});
window.addEventListener("pageshow", event => {if (event.persisted) el("reconnect").hidden = false;});
setInterval(() => send({type:"view"}), 1200);
connect();
