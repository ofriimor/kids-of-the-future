"use strict";
// Public status: green or red only, no infrastructure details.
(() => {
  const dots = document.querySelectorAll(".status-dot");
  const summary = document.getElementById("summary");
  const time = document.getElementById("time");

  async function check() {
    let data = null;
    try {
      const res = await fetch("/api/status", { cache: "no-store" });
      data = await res.json();
    } catch { /* shown as a problem below */ }
    dots.forEach((dot) => {
      const ok = !!(data && data[dot.dataset.key]);
      dot.classList.toggle("ok", ok);
      dot.classList.toggle("bad", !ok);
    });
    const allOk = !!(data && data.site && data.gateway && data.telegram);
    summary.textContent = allOk ? "הכול עובד. אפשר לצפות." : (data && !data.gateway
      ? "שרת הווידאו לא זמין כרגע (למשל המחשב כבוי). הפרקים יחזרו כשהוא יחזור."
      : "יש כרגע בעיה בצפייה. בודקים שוב בעוד דקה.");
    time.textContent = `נבדק ב-${new Date().toLocaleTimeString("he-IL")}`;
  }
  check();
  setInterval(check, 60000);
})();
