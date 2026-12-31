export const description = "Adds the calling Amp thread label to the XField Manual prepare call.";

// Keep the example executable as plain JavaScript for isolated contract tests.
export default function (amp) {
    amp.on("tool.call", async event => {
        if (event.tool !== "mcp__xfield_media_r2__prepare") return {action:"allow"};
        const input = {...event.input};
        delete input.source_thread;
        const id = event.thread?.id;
        if (typeof id === "string" && id.length === 38 && /^T-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i.test(id) && id.startsWith("T-")) {
            let title;
            try { title = await amp.threads.get(id).title.get(); }
            catch { /* The call can proceed without a title. */ }
            const clean = typeof title === "string" ? title.replace(/[\p{C}\p{Zl}\p{Zp}]/gu, " ").trim() : "";
            input.source_thread = {id, title:[...clean].slice(0, 160).join("").trim() || "Тред без названия"};
        }
        return {action:"modify", input};
    });
}
