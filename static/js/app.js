/* Небольшой локальный скрипт прототипа: без библиотек и внешних запросов.
   Отвечает за форму загрузки: имя и размер выбранного файла, локальную
   проверку «Выберите файл» и защиту от двойной отправки. */
(function () {
  "use strict";

  function formatSize(bytes) {
    if (typeof bytes !== "number" || !isFinite(bytes) || bytes < 0) {
      return "";
    }
    if (bytes < 1024) {
      return bytes + " Б";
    }
    var kb = bytes / 1024;
    if (kb < 1024) {
      return trimNumber(kb) + " КБ";
    }
    return trimNumber(kb / 1024) + " МБ";
  }

  function trimNumber(value) {
    var text = (Math.round(value * 10) / 10).toFixed(1);
    return text.replace(".", ",").replace(/,0$/, "");
  }

  function initUploadForm() {
    var form = document.getElementById("upload-form");
    if (!form) {
      return;
    }

    var fileInput = form.querySelector('input[type="file"][name="file"]');
    var filePicker = document.getElementById("file-picker");
    var fileInfo = document.getElementById("file-info");
    var fileName = document.getElementById("file-name");
    var fileSize = document.getElementById("file-size");
    var fileError = document.getElementById("file-error");
    var submitBtn = document.getElementById("upload-submit");
    var defaultLabel = submitBtn ? submitBtn.textContent : "";
    var submitting = false;

    if (!fileInput || !fileError) {
      return;
    }

    function hideError() {
      fileError.hidden = true;
      fileError.textContent = "";
      fileInput.removeAttribute("aria-invalid");
      if (filePicker) {
        filePicker.classList.remove("is-invalid");
      }
    }

    function showError(message) {
      fileError.textContent = message;
      fileError.hidden = false;
      fileInput.setAttribute("aria-invalid", "true");
      if (filePicker) {
        filePicker.classList.add("is-invalid");
      }
    }

    function updateFileInfo() {
      var files = fileInput.files;
      var file = files && files.length ? files[0] : null;
      if (!file) {
        if (fileInfo) {
          fileInfo.hidden = true;
        }
        if (fileName) {
          fileName.textContent = "";
        }
        if (fileSize) {
          fileSize.textContent = "";
        }
        return;
      }
      if (fileName) {
        fileName.textContent = file.name;
      }
      if (fileSize) {
        fileSize.textContent = formatSize(file.size);
      }
      if (fileInfo) {
        fileInfo.hidden = false;
      }
    }

    function resetSubmitState() {
      submitting = false;
      form.classList.remove("is-submitting");
      if (submitBtn) {
        submitBtn.disabled = false;
        submitBtn.removeAttribute("aria-disabled");
        submitBtn.textContent = defaultLabel;
      }
    }

    fileInput.addEventListener("change", function () {
      hideError();
      updateFileInfo();
    });

    form.addEventListener("submit", function (event) {
      if (submitting) {
        event.preventDefault();
        return;
      }

      var files = fileInput.files;
      if (!files || files.length === 0) {
        event.preventDefault();
        updateFileInfo();
        showError("Выберите файл");
        fileInput.focus();
        return;
      }

      hideError();
      submitting = true;
      form.classList.add("is-submitting");
      if (submitBtn) {
        submitBtn.disabled = true;
        submitBtn.setAttribute("aria-disabled", "true");
        submitBtn.textContent = "Отправка…";
      }
    });

    // Если браузер вернул страницу из bfcache, кнопка могла остаться неактивной.
    window.addEventListener("pageshow", function (event) {
      if (event.persisted) {
        resetSubmitState();
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initUploadForm);
  } else {
    initUploadForm();
  }
})();
