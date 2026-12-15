"use strict";
// The key travels after the '#', which the browser never sends by itself.
(async () => {
  const message = document.getElementById("message");
  const key = location.hash.slice(1);
  history.replaceState(null, "", "/open");
  if (!key) {
    message.textContent = "Откройте личную ссылку целиком.";
    return;
  }
  try {
    const response = await fetch("/api/web/session", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      credentials: "same-origin",
      body: JSON.stringify({ key }),
    });
    if (response.status === 204) location.replace("/");
    else message.textContent = "Ссылка не подходит.";
  } catch (e) {
    message.textContent = "Нет связи с сервером.";
  }
})();
