(function () {
  "use strict";

  // Sidebar collapse state & mobile drawer
  const sidebar = document.getElementById("app-sidebar");
  const collapseBtn = document.getElementById("sidebar-collapse-btn");
  const mobileBtn = document.getElementById("mobile-menu-btn");
  const sidebarBackdrop = document.getElementById("sidebar-backdrop");
  if (sidebar && localStorage.getItem("tp_sidebar_collapsed") === "1") {
    sidebar.classList.add("collapsed");
  }
  function setMobileSidebar(open) {
    if (!sidebar) return;
    sidebar.classList.toggle("mobile-open", open);
    if (sidebarBackdrop) sidebarBackdrop.hidden = !open;
    if (mobileBtn) mobileBtn.setAttribute("aria-expanded", open ? "true" : "false");
  }
  if (collapseBtn && sidebar) {
    collapseBtn.addEventListener("click", function () {
      if (window.matchMedia("(max-width: 900px)").matches) {
        setMobileSidebar(false);
        return;
      }
      const collapsed = sidebar.classList.toggle("collapsed");
      localStorage.setItem("tp_sidebar_collapsed", collapsed ? "1" : "0");
    });
  }
  if (mobileBtn && sidebar) {
    mobileBtn.addEventListener("click", function () {
      setMobileSidebar(!sidebar.classList.contains("mobile-open"));
    });
  }
  if (sidebarBackdrop) {
    sidebarBackdrop.addEventListener("click", function () {
      setMobileSidebar(false);
    });
  }
  if (sidebar) {
    sidebar.querySelectorAll(".sidebar-nav a, .sidebar-footer a").forEach(function (link) {
      link.addEventListener("click", function () {
        if (window.matchMedia("(max-width: 900px)").matches) {
          setMobileSidebar(false);
        }
      });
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

  // Inject CSRF token into all non-GET forms automatically
  const csrfMeta = document.querySelector('meta[name="csrf-token"]');
  const csrfToken = csrfMeta ? csrfMeta.getAttribute("content") : "";
  if (csrfToken) {
    document.querySelectorAll('form[method="post" i]').forEach(function (form) {
      if (!form.querySelector('input[name="csrf_token"]')) {
        const hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.name = "csrf_token";
        hidden.value = csrfToken;
        form.appendChild(hidden);
      }
    });
  }

  // Client switcher navigation without inline onchange
  document.querySelectorAll("[data-client-switch]").forEach(function (sel) {
    sel.addEventListener("change", function () {
      const section = sel.getAttribute("data-client-switch") || "inbox";
      if (sel.value) {
        window.location.href = "/clients/" + sel.value + "/" + section;
      }
    });
  });

  // Login password visibility toggle
  const togglePwBtn = document.getElementById("toggle-pw-btn");
  const pwInput = document.getElementById("login-password");
  if (togglePwBtn && pwInput) {
    togglePwBtn.addEventListener("click", function () {
      const isPw = pwInput.type === "password";
      pwInput.type = isPw ? "text" : "password";
      togglePwBtn.setAttribute("aria-label", isPw ? "Hide password" : "Show password");
    });
  }

  // Inbox Export panel toggle
  const toggleExportBtn = document.getElementById("toggle-export-btn");
  const exportPanel = document.getElementById("export-panel");
  if (toggleExportBtn && exportPanel) {
    toggleExportBtn.addEventListener("click", function () {
      exportPanel.hidden = !exportPanel.hidden;
    });
  }

  // Print button without inline onclick
  document.querySelectorAll("[data-print-trigger]").forEach(function (btn) {
    btn.addEventListener("click", function () {
      window.print();
    });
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

  // Preserve focus across inline field saves (stay on error, advance on success)
  const lastEditedKey = sessionStorage.getItem("tp_last_edited_field");
  if (lastEditedKey) {
    sessionStorage.removeItem("tp_last_edited_field");
    const box = document.getElementById("field-" + lastEditedKey);
    if (box) {
      if (box.classList.contains("has-error")) {
        const inp = box.querySelector('input[name="value"]');
        if (inp) inp.focus();
      } else {
        const allInputs = Array.from(
          document.querySelectorAll('.inline-edit-form input[name="value"]')
        );
        const curInp = box.querySelector('input[name="value"]');
        const idx = curInp ? allInputs.indexOf(curInp) : -1;
        const target = idx >= 0 && idx + 1 < allInputs.length ? allInputs[idx + 1] : curInp;
        if (target) target.focus();
      }
    }
  }

  document.querySelectorAll(".inline-edit-form").forEach(function (editForm) {
    editForm.addEventListener("submit", function () {
      const fld = editForm.querySelector('input[name="field"]');
      if (fld && fld.value) {
        sessionStorage.setItem("tp_last_edited_field", fld.value);
      }
    });
  });

  // Surface HTMX network/server errors clearly instead of failing silently
  document.body.addEventListener("htmx:responseError", function () {
    window.showToast("Request failed. Reload the page and try again.", "error");
  });
  document.body.addEventListener("htmx:sendError", function () {
    window.showToast("Network error: could not reach the server.", "error");
  });

  // Review document viewer zoom & rotate controls (preserve scroll center)
  const viewerImgs = document.querySelectorAll("[data-viewer-img]");
  let zoomPct = 100;
  let rotation = 0;
  function applyViewerTransform() {
    viewerImgs.forEach(function (img) {
      const frame = img.closest(".preview-frame");
      const prevW = frame ? frame.scrollWidth : 1;
      const prevL = frame ? frame.scrollLeft : 0;
      img.style.width = zoomPct + "%";
      img.style.maxWidth = zoomPct > 100 ? "none" : "100%";
      img.style.transformOrigin = "center center";
      img.style.transform = "rotate(" + rotation + "deg)";
      if (frame && prevW > 0) {
        frame.scrollLeft = (prevL / prevW) * frame.scrollWidth;
      }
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

  // Page-wide drag/drop + selected file name preview for #upload-dropzone
  const dropzone = document.getElementById("upload-dropzone");
  const fileInput = document.getElementById("file-input");
  const selectedPreview = document.getElementById("selected-files-preview");
  const uploadForm = document.getElementById("upload-form");

  function formatBytes(bytes) {
    if (bytes < 1024) return bytes + " B";
    if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
    return (bytes / (1024 * 1024)).toFixed(2) + " MB";
  }

  function renderSelectedFiles(fileList) {
    if (!selectedPreview) return;
    selectedPreview.innerHTML = "";
    if (!fileList || fileList.length === 0) {
      selectedPreview.hidden = true;
      return;
    }
    const header = document.createElement("div");
    header.className = "selected-files-summary";
    header.textContent = "Selected (" + fileList.length + " file" + (fileList.length === 1 ? "" : "s") + "):";
    selectedPreview.appendChild(header);

    const list = document.createElement("ul");
    list.className = "selected-files-list";
    Array.from(fileList).forEach(function (f) {
      const li = document.createElement("li");
      li.className = "selected-file-chip";
      const nameSpan = document.createElement("span");
      nameSpan.className = "mono";
      nameSpan.textContent = f.name;
      const sizeSpan = document.createElement("span");
      sizeSpan.className = "subtitle mono";
      sizeSpan.textContent = formatBytes(f.size);
      li.appendChild(nameSpan);
      li.appendChild(sizeSpan);
      list.appendChild(li);
    });
    selectedPreview.appendChild(list);
    selectedPreview.hidden = false;
  }

  if (fileInput) {
    ["change", "input"].forEach(function (evtName) {
      fileInput.addEventListener(evtName, function () {
        renderSelectedFiles(fileInput.files);
      });
    });
    if (fileInput.files && fileInput.files.length > 0) {
      renderSelectedFiles(fileInput.files);
    }
    window.addEventListener("pageshow", function () {
      renderSelectedFiles(fileInput.files);
    });
  }

  if (dropzone) {
    document.addEventListener("dragover", function (evt) {
      evt.preventDefault();
      dropzone.classList.add("dragover");
    });
    document.addEventListener("dragleave", function (evt) {
      if (evt.relatedTarget === null) dropzone.classList.remove("dragover");
    });
    document.addEventListener("drop", function (evt) {
      evt.preventDefault();
      dropzone.classList.remove("dragover");
      if (fileInput && evt.dataTransfer && evt.dataTransfer.files && evt.dataTransfer.files.length > 0) {
        const dt = new DataTransfer();
        Array.from(evt.dataTransfer.files).forEach(function (f) {
          dt.items.add(f);
        });
        fileInput.files = dt.files;
        renderSelectedFiles(fileInput.files);
      }
    });
  }

  if (uploadForm) {
    uploadForm.addEventListener("htmx:afterRequest", function (evt) {
      const submitBtn = uploadForm.querySelector('button[type="submit"]');
      if (submitBtn) {
        submitBtn.classList.remove("is-loading");
        submitBtn.disabled = false;
      }
      if (evt.detail && evt.detail.successful) {
        if (fileInput) fileInput.value = "";
        renderSelectedFiles(null);
      }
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

  // PWA Service Worker registration & native install prompt
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/sw.js").catch(function () {});
  }
  let deferredInstallPrompt = null;
  const installBtn = document.getElementById("pwa-install-btn");
  window.addEventListener("beforeinstallprompt", function (evt) {
    evt.preventDefault();
    deferredInstallPrompt = evt;
    if (installBtn) installBtn.hidden = false;
  });
  if (installBtn) {
    installBtn.addEventListener("click", function () {
      if (!deferredInstallPrompt) return;
      deferredInstallPrompt.prompt();
      deferredInstallPrompt.userChoice.finally(function () {
        deferredInstallPrompt = null;
        installBtn.hidden = true;
      });
    });
  }
  window.addEventListener("appinstalled", function () {
    deferredInstallPrompt = null;
    if (installBtn) installBtn.hidden = true;
  });
})();
