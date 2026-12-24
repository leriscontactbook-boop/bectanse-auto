(() => {
  "use strict";

  const deadline = Date.parse("2026-12-25T23:59:00+01:00");
  const sessionKey = "bectanse-noel-popup-20261225";
  if (Date.now() >= deadline || location.hash === "#offres-noel") return;
  try { if (sessionStorage.getItem(sessionKey)) return; } catch (_) {}

  const style = document.createElement("style");
  style.textContent = `
    .noel-modal{position:fixed;inset:0;z-index:2147483000;display:grid;place-items:center;padding:16px;background:rgba(3,4,6,.78);backdrop-filter:blur(9px)}
    .noel-modal[hidden]{display:none}
    .noel-modal__card{box-sizing:border-box;position:relative;overflow:auto;width:min(510px,100%);max-height:calc(100dvh - 32px);padding:38px 34px 30px;border:1px solid rgba(255,126,53,.65);border-radius:26px;background:radial-gradient(circle at 50% -25%,rgba(255,103,30,.35),transparent 55%),linear-gradient(145deg,#18100e,#090b0d 70%);box-shadow:0 30px 90px #000c;color:#fff;text-align:center;font-family:Arial,sans-serif}
    .noel-modal__close{position:absolute;right:14px;top:14px;display:grid;place-items:center;width:42px;height:42px;border:1px solid #ffffff35;border-radius:50%;background:#ffffff0b;color:#fff;cursor:pointer}
    .noel-modal__brand{margin:0 0 24px;color:#ffab76;font-size:11px;font-weight:800;letter-spacing:.16em;text-transform:uppercase}
    .noel-modal__gift{width:54px;height:54px;margin:0 auto 14px;color:#ff8244}
    .noel-modal__tag{margin:0;color:#ffac79;font-size:12px;font-weight:800;letter-spacing:.15em;text-transform:uppercase}
    .noel-modal__title{margin:12px 0 10px;color:#fff;font-size:clamp(30px,7vw,45px);line-height:1.04;letter-spacing:-.045em;font-weight:800}
    .noel-modal__title span{color:#ff6b28}
    .noel-modal__copy{margin:0 auto 18px;color:#e4d9d2;font-size:15px;line-height:1.5}
    .noel-modal__price{display:flex;align-items:baseline;justify-content:center;gap:13px;margin:0 0 15px}.noel-modal__price del{color:#b5aaa4;font-size:21px}.noel-modal__price strong{color:#ff7b35;font-size:46px;line-height:1;font-weight:900}
    .noel-modal__timer{display:flex;justify-content:center;gap:8px;margin:0 0 18px}.noel-modal__unit{min-width:62px;padding:9px 5px;border:1px solid #ffab6e3d;border-radius:10px;background:#ffffff0b}.noel-modal__unit b{display:block;font-size:23px;line-height:1.2;font-variant-numeric:tabular-nums}.noel-modal__unit small{color:#d8c5b8;font-size:10px;text-transform:uppercase;letter-spacing:.06em}
    .noel-modal__cta{display:flex;align-items:center;justify-content:center;min-height:56px;width:100%;border:0;border-radius:12px;background:#ff6625;color:#160a05;font-size:16px;font-weight:800;cursor:pointer;text-decoration:none}.noel-modal__cta:hover{background:#ff864c}.noel-modal__close:focus-visible,.noel-modal__cta:focus-visible{outline:3px solid #fff;outline-offset:3px}
    .noel-modal__terms{margin:13px 0 0;color:#d5c5bb;font-size:12px;line-height:1.5}.noel-modal__terms a{color:#ffd0b5;text-decoration:underline}
    @media(max-width:480px){.noel-modal__card{padding:34px 22px 24px}.noel-modal__brand{margin-bottom:15px}.noel-modal__gift{width:44px;height:44px;margin-bottom:9px}.noel-modal__title{font-size:32px}.noel-modal__price strong{font-size:39px}.noel-modal__unit{min-width:54px}}
    @media(prefers-reduced-motion:reduce){.noel-modal *{scroll-behavior:auto!important}}
  `;
  document.head.appendChild(style);
  const modal = document.createElement("div");
  modal.className = "noel-modal";
  modal.hidden = true;
  modal.innerHTML = `<section class="noel-modal__card" role="dialog" aria-modal="true" aria-labelledby="noel-modal-title" aria-describedby="noel-modal-copy">
    <button class="noel-modal__close" type="button" aria-label="Fermer"><svg aria-hidden="true" focusable="false" width="18" height="18" viewBox="0 0 24 24"><path d="M5 5l14 14M19 5 5 19" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/></svg></button>
    <p class="noel-modal__brand">Bectanse Académie</p>
    <svg class="noel-modal__gift" aria-hidden="true" focusable="false" width="54" height="54" viewBox="0 0 48 48"><path d="M5 21h38v7H5zM8 28h32v15H8zM24 21v22M5 21h38M24 21c-11 0-15-2-15-7a5 5 0 0 1 9-3l6 10Zm0 0c11 0 15-2 15-7a5 5 0 0 0-9-3l-6 10Z" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg>
    <p class="noel-modal__tag">Offre de Noël</p><h2 id="noel-modal-title" class="noel-modal__title">Ton cadeau <span>t’attend.</span></h2>
    <p id="noel-modal-copy" class="noel-modal__copy">Découvre l’Académie pendant un mois à 0 € d’abonnement.</p>
    <div class="noel-modal__price"><del>500 €</del><strong>0 €</strong></div>
    <div class="noel-modal__timer" aria-label="Temps restant avant la fin de l’offre"><div class="noel-modal__unit"><b data-time="days">00</b><small>jours</small></div><div class="noel-modal__unit"><b data-time="hours">00</b><small>heures</small></div><div class="noel-modal__unit"><b data-time="minutes">00</b><small>minutes</small></div><div class="noel-modal__unit"><b data-time="seconds">00</b><small>secondes</small></div></div>
    <button class="noel-modal__cta" type="button">Découvrir mon cadeau</button>
    <p class="noel-modal__terms">Offre jusqu’au 25 décembre à 23 h 59, heure de Paris. Accès soumis à validation et aux <a href="#offres-noel">conditions de l’offre</a>.</p>
  </section>`;
  document.body.appendChild(modal);
  const closeButton = modal.querySelector(".noel-modal__close");
  const offerButton = modal.querySelector(".noel-modal__cta");
  let previousFocus;
  let interval;

  function close() {
    modal.hidden = true;
    clearInterval(interval);
    try { sessionStorage.setItem(sessionKey, "1"); } catch (_) {}
    if (previousFocus && previousFocus.isConnected) previousFocus.focus({ preventScroll: true });
  }
  function goToOffer(event) {
    if (event) event.preventDefault();
    close();
    const section = document.getElementById("vip-pricing-noel");
    if (!section) { location.hash = "offres-noel"; return; }
    const frame = section.querySelector("iframe");
    try {
      const card = frame && frame.contentDocument.querySelector(".bf-card");
      if (card) {
        const track = card.closest(".pricing-grid");
        if (track) track.scrollLeft = 0;
        const top = window.scrollY + frame.getBoundingClientRect().top + card.getBoundingClientRect().top - 110;
        window.scrollTo({ top: Math.max(0, top), behavior: "smooth" });
        return;
      }
    } catch (_) {}
    section.scrollIntoView({ behavior: "smooth", block: "start" });
  }
  function tick() {
    const remaining = Math.max(0, Math.floor((deadline - Date.now()) / 1000));
    if (!remaining) { close(); return; }
    const values = { days: Math.floor(remaining / 86400), hours: Math.floor(remaining / 3600) % 24, minutes: Math.floor(remaining / 60) % 60, seconds: remaining % 60 };
    for (const [unit, value] of Object.entries(values)) modal.querySelector(`[data-time="${unit}"]`).textContent = String(value).padStart(2, "0");
  }
  closeButton.addEventListener("click", close);
  offerButton.addEventListener("click", goToOffer);
  modal.querySelector(".noel-modal__terms a").addEventListener("click", goToOffer);
  modal.addEventListener("click", (event) => { if (event.target === modal) close(); });
  document.addEventListener("keydown", (event) => {
    if (modal.hidden) return;
    if (event.key === "Escape") close();
    if (event.key === "Tab") {
      const focusable = [closeButton, offerButton, modal.querySelector(".noel-modal__terms a")];
      if (event.shiftKey && document.activeElement === focusable[0]) { event.preventDefault(); focusable[focusable.length - 1].focus(); }
      else if (!event.shiftKey && document.activeElement === focusable[focusable.length - 1]) { event.preventDefault(); focusable[0].focus(); }
    }
  });
  setTimeout(() => {
    if (Date.now() >= deadline) return;
    previousFocus = document.activeElement;
    modal.hidden = false;
    tick();
    interval = setInterval(tick, 1000);
    closeButton.focus({ preventScroll: true });
  }, 1000);
})();
