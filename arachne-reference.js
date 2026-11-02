(function () {
    "use strict";

    const paths = {
        home: '<path d="m3 10 9-7 9 7v10a1 1 0 0 1-1 1h-5v-7H9v7H4a1 1 0 0 1-1-1z"/>',
        chat: '<path d="M20 11.5a7.5 7.5 0 0 1-7.5 7.5H7l-4 3v-6.2a7.5 7.5 0 1 1 17-4.3Z"/>',
        image: '<rect x="3" y="4" width="18" height="16" rx="2"/><circle cx="8.5" cy="9" r="1.3"/><path d="m4 17 5-5 3 3 3-4 5 5"/>',
        folder: '<path d="M3 7a2 2 0 0 1 2-2h5l2 2h7a2 2 0 0 1 2 2v10H3z"/>',
        tool: '<path d="M14.5 6.5a5 5 0 0 0-6 6L3 18l3 3 5.5-5.5a5 5 0 0 0 6-6l-3.5 3.5-3-3z"/>',
        pin: '<path d="M20 10c0 5-8 11-8 11S4 15 4 10a8 8 0 1 1 16 0Z"/><circle cx="12" cy="10" r="2.5"/>',
        code: '<path d="m8 4-5 8 5 8m8-16 5 8-5 8M14 3l-4 18"/>',
        settings: '<circle cx="12" cy="12" r="3"/><path d="M10 2h4l.6 2.3 2 .8 2-.9 2.8 2.8-.9 2 .8 2L23 12l-1.7 1-.8 2 .9 2-2.8 2.8-2-.9-2 .8L14 22h-4l-.6-2.3-2-.8-2 .9-2.8-2.8.9-2-.8-2L1 12l1.7-1 .8-2-.9-2 2.8-2.8 2 .9 2-.8z"/>',
        clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3.5 2"/>',
        cloud: '<path d="M20 17a4 4 0 0 0-3-6.7 5.5 5.5 0 0 0-10.5 1.4A4 4 0 0 0 7 20h12a4 4 0 0 0 1-3Z"/>',
        globe: '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c-3 3-3 15 0 18m0-18c3 3 3 15 0 18"/>',
        terminal: '<rect x="2" y="4" width="20" height="16" rx="2"/><path d="m6 9 3 3-3 3m6 0h5"/>',
        info: '<circle cx="12" cy="12" r="9"/><path d="M12 11v6m0-10h.01"/>',
        send: '<path d="m22 2-7 20-3.5-8.5L3 10zM22 2 11.5 13.5"/>',
        mic: '<rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v5m-4 0h8"/>',
        camera: '<rect x="3" y="5.5" width="13.5" height="13" rx="2.5"/><path d="m16.5 10 4.5-3v10l-4.5-3"/>',
        stop: '<rect x="6" y="6" width="12" height="12" rx="2"/>',
        user: '<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>'
    };

    function icon(name) {
        if (name === "spider") return '<img src="arachne-spider.svg" alt="">';
        return '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + (paths[name] || paths.info) + '</svg>';
    }
    document.querySelectorAll("[data-arachne-nav]").forEach(function (button) {
        const name = button.dataset.arachneNav;
        const navIcon = button.querySelector(".nav-icon");
        if (navIcon) navIcon.dataset.icon = ({ assistant: "chat", intelligence: "pin", coding: "code", image: "image", files: "folder", tools: "tool" })[name] || name;
        if (name === "assistant") button.querySelector(".nav-label").textContent = "Chat";
        if (name === "image") button.querySelector(".nav-label").textContent = "Image Upload";
    });
    document.querySelectorAll("[data-icon]").forEach(function (element) {
        element.innerHTML = icon(element.dataset.icon);
    });

    const wave = document.querySelector("#arachneCore .voice-wave svg");
    if (wave) {
        wave.setAttribute("viewBox", "0 0 400 80");
        wave.setAttribute("preserveAspectRatio", "none");
        wave.replaceChildren();
        for (let i = 0; i < 96; i++) {
            const distance = Math.abs(i - 47.5) / 47.5;
            const envelope = Math.pow(Math.max(0, 1 - distance), 2.5);
            const mirroredIndex = Math.min(i, 95 - i);
            const variation = .62 + .38 * Math.abs(Math.sin(mirroredIndex * 2.19) * Math.cos(mirroredIndex * .77));
            const height = 2 + envelope * variation * 67;
            const bar = document.createElementNS("http://www.w3.org/2000/svg", "rect");
            bar.setAttribute("x", String(i * 4.16));
            bar.setAttribute("y", String((80 - height) / 2));
            bar.setAttribute("width", "1.7");
            bar.setAttribute("height", String(height));
            bar.setAttribute("rx", ".8");
            bar.setAttribute("class", "wave-bar");
            bar.style.setProperty("--bar-delay", (i % 11) * -73 + "ms");
            wave.appendChild(bar);
        }
    }

    const actions = { uploadButton: "image", sendButton: "send", voiceButton: "mic", cameraButton: "camera", stopButton: "stop" };
    function decorateActions() {
        Object.entries(actions).forEach(function ([id, name]) {
            const button = document.getElementById(id);
            if (button && !button.querySelector("svg")) {
                const graphic = document.createElement("span");
                graphic.className = "action-icon";
                graphic.setAttribute("aria-hidden", "true");
                graphic.innerHTML = icon(name);
                button.prepend(graphic);
            }
        });
    }
    decorateActions();
    ["voiceButton", "stopButton"].forEach(function (id) {
        const button = document.getElementById(id);
        if (button) new MutationObserver(decorateActions).observe(button, { childList: true });
    });
    const voiceControl = document.getElementById("voiceButton");
    new MutationObserver(function () {
        document.getElementById("arachneCore").classList.toggle("listening", voiceControl.classList.contains("listening"));
    }).observe(voiceControl, { attributes: true, attributeFilter: ["class"] });

    const response = document.getElementById("response");
    function decorateMessages() {
        response.querySelectorAll(".chat-message:not([data-decorated])").forEach(function (message) {
            message.dataset.decorated = "true";
            const avatar = document.createElement("span");
            avatar.className = "message-avatar";
            avatar.setAttribute("aria-hidden", "true");
            avatar.innerHTML = icon(message.classList.contains("user-message") ? "user" : "chat");
            message.prepend(avatar);
        });
    }
    function updateActivity() {
        const list = document.getElementById("recentActivity");
        let entries = [];
        try { entries = typeof conversationHistory === "undefined" ? [] : conversationHistory.slice(-5).reverse(); } catch (_) {}
        list.replaceChildren();
        if (!entries.length || (entries.length === 1 && entries[0].text === "Hi, I'm Arachne. What can I help you with?")) {
            const empty = document.createElement("p"); empty.className = "rail-empty"; empty.textContent = "No recent activity yet."; list.appendChild(empty); return;
        }
        entries.forEach(function (entry) {
            const row = document.createElement("div"); row.className = "rail-activity";
            const graphic = document.createElement("span"); graphic.innerHTML = icon(entry.role === "user" ? "user" : "chat");
            const copy = document.createElement("div");
            const title = document.createElement("strong"); title.textContent = entry.role === "user" ? "You" : "Arachne";
            const detail = document.createElement("small");
            let displayText = entry.text;
            if (entry.role === "assistant" && typeof extractAnswer === "function") displayText = extractAnswer(displayText) || displayText;
            detail.textContent = displayText.replace(/\s+/g, " ").slice(0, 62);
            const time = document.createElement("time");
            time.dateTime = entry.timestamp || "";
            time.textContent = entry.timestamp ? new Date(entry.timestamp).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "";
            copy.append(title, detail, time); row.append(graphic, copy); list.appendChild(row);
        });
    }
    function scrollToLatest() { response.scrollTop = response.scrollHeight; }
    new MutationObserver(function () {
        decorateMessages(); updateActivity();
        requestAnimationFrame(scrollToLatest);
        setTimeout(scrollToLatest, 60);
    }).observe(response, { childList: true });
    decorateMessages(); updateActivity();
    window.addEventListener("load", function () { requestAnimationFrame(scrollToLatest); });
    setTimeout(scrollToLatest, 120);
    setTimeout(scrollToLatest, 500);

    const conversationTools = document.querySelector("#assistantView .assistant-tools");
    const settingsPanel = document.querySelector("#assistantView .side");
    if (conversationTools && settingsPanel) settingsPanel.prepend(conversationTools);

    function refreshRail() {
        const now = new Date();
        const desktop = !!(window.pywebview && window.pywebview.api);
        document.getElementById("headerRuntime").textContent = desktop ? "Desktop app" : "Browser view";
        document.getElementById("headerClock").textContent = now.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
        document.getElementById("railRuntime").textContent = desktop ? "Desktop" : "Browser";
        document.getElementById("railTime").textContent = now.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
        document.getElementById("railDate").textContent = now.toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" });
        document.getElementById("railBridge").textContent = document.getElementById("pcStatus").textContent.trim();
        const workspace = document.getElementById("codingWorkspaceInput").value.trim();
        document.getElementById("railWorkspace").textContent = workspace ? workspace.split(/[\\/]/).filter(Boolean).pop() : "No workspace selected";
        document.getElementById("railCodingStatus").textContent = desktop ? document.getElementById("codingStatus").textContent.trim() : "Desktop app required";
        try {
            if (currentWeather) {
                document.getElementById("railWeatherTitle").textContent = String(currentWeather.temperature) + "°C · " + currentWeather.condition;
                document.getElementById("railWeatherDetail").textContent = "Local weather · updated " + new Date(currentWeather.updated).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
            } else {
                document.getElementById("railWeatherDetail").textContent = document.getElementById("weatherStatus").textContent.trim() || "Waiting for location";
            }
        } catch (_) {}
    }
    refreshRail(); setInterval(refreshRail, 5000);
    window.addEventListener("pywebviewready", refreshRail);
    document.getElementById("codingWorkspaceInput").addEventListener("input", refreshRail);
    document.querySelectorAll("[data-rail-action]").forEach(function (button) {
        button.addEventListener("click", function () {
            const target = button.dataset.railAction === "chat" ? "assistant" : button.dataset.railAction;
            document.querySelector('[data-arachne-nav="' + target + '"]').click();
        });
    });
    const imageInput = document.getElementById("imageUploadInput");
    const imagePreview = document.getElementById("imageViewPreview");
    const imageStatus = document.getElementById("imageViewStatus");
    let previewUrl = null;
    document.getElementById("imageViewChoose").addEventListener("click", function () {
        if (!window.pywebview || !window.pywebview.api || !window.pywebview.api.upload_image) {
            imageStatus.textContent = "Image upload requires the Arachne desktop app.";
        }
        document.getElementById("uploadButton").click();
    });
    document.getElementById("imageViewChat").addEventListener("click", function () {
        document.querySelector('[data-arachne-nav="assistant"]').click();
    });
    imageInput.addEventListener("change", function () {
        const file = imageInput.files && imageInput.files[0];
        if (!file || !file.type.startsWith("image/")) return;
        if (previewUrl) URL.revokeObjectURL(previewUrl);
        previewUrl = URL.createObjectURL(file);
        imagePreview.replaceChildren();
        const image = document.createElement("img");
        image.src = previewUrl;
        image.alt = "Selected image preview";
        const name = document.createElement("strong");
        name.textContent = file.name;
        imagePreview.append(image, name);
        imageStatus.textContent = "Uploading " + file.name + " to Arachne...";
    });
    new MutationObserver(function () {
        try {
            if (typeof pendingImage !== "undefined" && pendingImage && pendingImage.filename) {
                imageStatus.textContent = pendingImage.filename + " is ready. Open chat to ask about it.";
            }
        } catch (_) {}
    }).observe(response, { childList: true });
    document.getElementById("headerSettings").addEventListener("click", function () {
        document.querySelector('[data-arachne-nav="settings"]').click();
    });
})();
