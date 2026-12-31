(() => {
  "use strict";

  const offerUrl = "/static/vip-modern/offre-noel.html?v=20270115-1";
  const freeAccessUrl = "/accesgratuit";
  const offerId = "vip-pricing-noel";
  const styleId = "vip-pricing-noel-style";
  const style = `
    #abonnements, #candidature { display: none !important; }
    #${offerId} { position: relative; z-index: 1; width: 100%; margin: 0; scroll-margin-top: 24px; background: #070808; }
    #${offerId} iframe { display: block; width: 100%; min-height: 880px; border: 0; overflow: hidden; background: #070808; }
    #formation > div.mx-auto.max-w-7xl > div.mt-10.rounded-3xl:nth-of-type(2) { display: none !important; }
    @media (max-width: 700px) { #${offerId} iframe { min-height: 720px; } }
  `;

  function installStyle() {
    if (document.getElementById(styleId)) return;
    const node = document.createElement("style");
    node.id = styleId;
    node.textContent = style;
    document.head.appendChild(node);
  }

  function updateExplorerCtas() {
    document.querySelectorAll("a").forEach((link) => {
      if (link.textContent.trim() !== "Créer mon compte gratuit") return;
      link.textContent = "Essayer gratuitement";
      link.href = freeAccessUrl;
    });
  }

  function resizeFrame(frame) {
    try {
      const doc = frame.contentDocument;
      if (!doc) return;
      const root = doc.documentElement;
      const body = doc.body;
      const height = Math.max(root.scrollHeight, root.offsetHeight, body.scrollHeight, body.offsetHeight);
      if (height > 0) frame.style.height = `${height}px`;
    } catch (_) {
      // The responsive minimum height remains available if the document is not ready.
    }
  }

  function insertOffer() {
    let section = document.getElementById(offerId);
    if (!section) {
      section = document.createElement("section");
      section.id = offerId;
      section.setAttribute("aria-label", "Offres 2027 Bectanse Académie");
      section.innerHTML = `<iframe title="Offres 2027 Bectanse Académie" src="${offerUrl}" loading="eager"></iframe>`;
      const pricingAnchor = document.getElementById("pour-toi");
      if (pricingAnchor) pricingAnchor.insertAdjacentElement("afterend", section);
    }
    const frame = section.querySelector("iframe");
    if (frame && !frame.dataset.offerResizeBound) {
      frame.dataset.offerResizeBound = "true";
      frame.addEventListener("load", () => {
        resizeFrame(frame);
        setTimeout(() => resizeFrame(frame), 150);
        setTimeout(() => resizeFrame(frame), 600);
      });
    }
    if (frame) resizeFrame(frame);
  }

  let offerHashHandled = false;
  function focusOfferFromHash() {
    if (offerHashHandled || location.hash !== "#offres-noel") return;
    const section = document.getElementById(offerId);
    if (!section) return;
    offerHashHandled = true;
    // The VIP shell restores its hero position shortly after load.  Wait for
    // that restoration before honoring a shared offer link.
    setTimeout(() => section.scrollIntoView({ block: "start", behavior: "auto" }), 700);
  }

  function applyOffer() {
    installStyle();
    updateExplorerCtas();
    insertOffer();
    focusOfferFromHash();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", applyOffer, { once: true });
  } else {
    applyOffer();
  }
  const observer = new MutationObserver(applyOffer);
  observer.observe(document.documentElement, { childList: true, subtree: true });
  setTimeout(() => observer.disconnect(), 30000);
  [300, 1200, 3000, 6000, 10000].forEach((delay) => setTimeout(applyOffer, delay));
  window.addEventListener("load", applyOffer, { once: true });
})();
