(function () {
  "use strict";

  // Sidebar collapse state
  const sidebar = document.getElementById("app-sidebar");
  const collapseBtn = document.getElementById("sidebar-collapse-btn");
  const mobileBtn = document.getElementById("mobile-menu-btn");
  if (sidebar && localStorage.getItem("tp_sidebar_collapsed") === "1") {
    sidebar.classList.add("collapsed");
  }
  if (collapseBtn && sidebar) {
    collapseBtn.addEventListener("click", function () {
      const collapsed = sidebar.classList.toggle("collapsed");
      localStorage.setItem("tp_sidebar_collapsed", collapsed ? "1" : "0");
    });
  }
  if (mobileBtn && sidebar) {
    mobileBtn.addEventListener("click", function () {
      sidebar.classList.toggle("mobile-open");
    });
  }

  // Toast helper
  window.showToast = function (message, type) {
    const region = document.getElementById("toast-region");
    if (!region) return;
    const toast = document.createElement("div");
    toast.className = "toast " + (type === "error" ? "toast-error" : "toast-success");
    toast.setAttribute("role", "status");
    toast.textContent = message;
    region.appendChild(toast);
    if (type !== "error") {
      setTimeout(function () {
        toast.remove();
      }, 5000);
    }
  };

  // Accessible Modal with Esc + simple focus trap
  let lastFocused = null;
  function closeAllModals() {
    document.querySelectorAll(".modal-backdrop").forEach(function (m) {
      m.hidden = true;
    });
    if (lastFocused && typeof lastFocused.focus === "function") {
      lastFocused.focus();
    }
  }
  document.querySelectorAll("[data-modal-open]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      const targetId = btn.getAttribute("data-modal-open");
      const modal = targetId ? document.getElementById(targetId) : null;
      if (!modal) return;
      lastFocused = document.activeElement;
      modal.hidden = false;
      const firstInput = modal.querySelector("input, select, textarea, button");
      if (firstInput) firstInput.focus();
    });
  });
  document.querySelectorAll("[data-modal-close]").forEach(function (btn) {
    btn.addEventListener("click", closeAllModals);
  });
  document.addEventListener("keydown", function (evt) {
    if (evt.key === "Escape") closeAllModals();
  });

  // Prevent double-submit & show loading state
  document.querySelectorAll("form").forEach(function (form) {
    form.addEventListener("submit", function () {
      const submitBtn = form.querySelector('button[type="submit"]');
      if (submitBtn && !form.hasAttribute("data-allow-multi-submit")) {
        submitBtn.classList.add("is-loading");
        submitBtn.disabled = true;
      }
    });
  });

  // Review document viewer zoom & rotate controls
  const viewerImgs = document.querySelectorAll("[data-viewer-img]");
  let zoomPct = 100;
  let rotation = 0;
  function applyViewerTransform() {
    viewerImgs.forEach(function (img) {
      img.style.width = zoomPct + "%";
      img.style.transform = "rotate(" + rotation + "deg)";
    });
  }
  document.querySelectorAll("[data-zoom]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      const mode = btn.getAttribute("data-zoom");
      if (mode === "fit") zoomPct = 100;
      else if (mode === "in") zoomPct = Math.min(200, zoomPct + 25);
      else if (mode === "out") zoomPct = Math.max(50, zoomPct - 25);
      else if (mode === "150") zoomPct = 150;
      applyViewerTransform();
    });
  });
  const rotateBtn = document.querySelector("[data-rotate]");
  if (rotateBtn) {
    rotateBtn.addEventListener("click", function () {
      rotation = (rotation + 90) % 360;
      applyViewerTransform();
    });
  }

  // Page-wide drag highlight for dropzone
  const dropzone = document.getElementById("upload-dropzone");
  if (dropzone) {
    document.addEventListener("dragover", function (evt) {
      evt.preventDefault();
      dropzone.classList.add("dragover");
    });
    document.addEventListener("dragleave", function (evt) {
      if (evt.relatedTarget === null) dropzone.classList.remove("dragover");
    });
  }

  // Unsaved-changes warning on settings form
  const settingsForm = document.querySelector("[data-warn-unsaved]");
  if (settingsForm) {
    let dirty = false;
    settingsForm.addEventListener("input", function () {
      dirty = true;
    });
    settingsForm.addEventListener("submit", function () {
      dirty = false;
    });
    window.addEventListener("beforeunload", function (evt) {
      if (dirty) {
        evt.preventDefault();
        evt.returnValue = "";
      }
    });
  }
})();
