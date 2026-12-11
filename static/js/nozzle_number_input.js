(function () {
    "use strict";

    function cleanNumberField(field) {
        const digits = field.value.replace(/\D/g, "");
        if (digits) field.value = digits;
    }

    function cleanExistingFields() {
        document.querySelectorAll("[data-nozzle-number]").forEach(cleanNumberField);
    }

    document.addEventListener("input", function (event) {
        const field = event.target.closest("[data-nozzle-number]");
        if (field) cleanNumberField(field);
    });

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", cleanExistingFields);
    } else {
        cleanExistingFields();
    }
})();
