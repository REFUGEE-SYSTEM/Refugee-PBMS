/** @odoo-module **/

const MNEMONIC_CHAR_RE = /^[A-Za-z0-9 _-]$/;
const MNEMONIC_STRIP_RE = /[^A-Za-z0-9 _-]/g;
const POSITIVE_NUM_CHAR_RE = /^[0-9.]$/;

function isMnemonicInput(el) {
    if (!el || el.tagName !== "INPUT") {
        return false;
    }
    return Boolean(el.closest('[name="program_mnemonic"], [name="mnemonic"]'));
}

function isPositiveQuantityInput(el) {
    if (!el || el.tagName !== "INPUT") {
        return false;
    }
    return Boolean(el.closest('[name="max_quantity"], [name="quantity"]'));
}

function isDomainAgeInput(el) {
    if (!el || el.tagName !== "INPUT") {
        return false;
    }
    const cond = el.closest(".o_tree_editor_condition");
    if (!cond) {
        return false;
    }
    const editors = cond.querySelectorAll(".o_tree_editor_editor");
    if (editors.length < 3) {
        return false;
    }
    const fieldText = (editors[0].textContent || "").trim().toLowerCase();
    const valueEditor = editors[editors.length - 1];
    return /\bage\b/.test(fieldText) && valueEditor.contains(el);
}

function sanitizePositiveNumber(raw) {
    let out = raw.replace(/[^0-9.]/g, "");
    const dotIdx = out.indexOf(".");
    if (dotIdx !== -1) {
        out = out.slice(0, dotIdx + 1) + out.slice(dotIdx + 1).replace(/\./g, "");
    }
    return out;
}

function showMnemonicError(el, message) {
    const wrapper = el.closest('[name="program_mnemonic"], [name="mnemonic"]');
    if (!wrapper) {
        return;
    }
    wrapper.classList.add("o_field_invalid");
    el.classList.add("is-invalid");
    let errEl = wrapper.querySelector(".rms-mnemonic-error");
    if (!errEl) {
        errEl = document.createElement("div");
        errEl.className = "rms-mnemonic-error text-danger small mt-1";
        wrapper.appendChild(errEl);
    }
    errEl.textContent = message;
}

function clearMnemonicError(el) {
    const wrapper = el.closest('[name="program_mnemonic"], [name="mnemonic"]');
    if (!wrapper) {
        return;
    }
    wrapper.classList.remove("o_field_invalid");
    el.classList.remove("is-invalid");
    const errEl = wrapper.querySelector(".rms-mnemonic-error");
    if (errEl) {
        errEl.remove();
    }
}

function showQuantityError(el, message) {
    const wrapper = el.closest('[name="max_quantity"], [name="quantity"]');
    if (!wrapper) {
        return;
    }
    wrapper.classList.add("o_field_invalid");
    el.classList.add("is-invalid");
    let errEl = wrapper.querySelector(".rms-qty-error");
    if (!errEl) {
        errEl = document.createElement("div");
        errEl.className = "rms-qty-error text-danger small mt-1";
        wrapper.appendChild(errEl);
    }
    errEl.textContent = message;
}

function clearQuantityError(el) {
    const wrapper = el.closest('[name="max_quantity"], [name="quantity"]');
    if (!wrapper) {
        return;
    }
    wrapper.classList.remove("o_field_invalid");
    el.classList.remove("is-invalid");
    const errEl = wrapper.querySelector(".rms-qty-error");
    if (errEl) {
        errEl.remove();
    }
}

function showDomainAgeError(el, message) {
    const node = el.closest(".o_tree_editor_node") || el.closest(".o_tree_editor_row");
    if (!node) {
        return;
    }
    el.classList.add("is-invalid");
    let errEl = node.querySelector(".rms-age-error");
    if (!errEl) {
        errEl = document.createElement("div");
        errEl.className = "rms-age-error text-danger small mt-1";
        node.appendChild(errEl);
    }
    errEl.textContent = message;
}

function clearDomainAgeError(el) {
    const node = el.closest(".o_tree_editor_node") || el.closest(".o_tree_editor_row");
    if (!node) {
        return;
    }
    el.classList.remove("is-invalid");
    const errEl = node.querySelector(".rms-age-error");
    if (errEl) {
        errEl.remove();
    }
}

function checkDomainAgeElement(el) {
    const raw = (el.value || "").trim();
    if (raw === "") {
        clearDomainAgeError(el);
        return;
    }
    const num = Number(raw);
    if (!Number.isNaN(num) && (num <= 0 || num > 120)) {
        const msg =
            num <= 0
                ? "No negative and zero age are applicable."
                : "Age must be within the business-approved range (1 to 120).";
        showDomainAgeError(el, msg);
    } else {
        clearDomainAgeError(el);
    }
}

document.addEventListener(
    "keydown",
    (ev) => {
        if (ev.ctrlKey || ev.metaKey || ev.altKey) {
            return;
        }
        if (isMnemonicInput(ev.target)) {
            if (ev.key && ev.key.length === 1 && !MNEMONIC_CHAR_RE.test(ev.key)) {
                ev.preventDefault();
                showMnemonicError(ev.target, "Special characters are not applicable.");
            } else if (ev.key && ev.key.length === 1) {
                clearMnemonicError(ev.target);
            }
            return;
        }
        if (isPositiveQuantityInput(ev.target)) {
            if (ev.key && ev.key.length === 1 && !POSITIVE_NUM_CHAR_RE.test(ev.key)) {
                ev.preventDefault();
            }
        }
    },
    true
);

document.addEventListener(
    "input",
    (ev) => {
        const el = ev.target;
        if (isMnemonicInput(el)) {
            const raw = el.value || "";
            const cleaned = raw.replace(MNEMONIC_STRIP_RE, "");
            if (cleaned !== raw) {
                const pos = el.selectionStart || 0;
                const removedBefore = raw.slice(0, pos).replace(MNEMONIC_STRIP_RE, "").length;
                el.value = cleaned;
                if (typeof el.setSelectionRange === "function") {
                    el.setSelectionRange(removedBefore, removedBefore);
                }
                showMnemonicError(el, "Special characters are not applicable.");
            } else {
                clearMnemonicError(el);
            }
            return;
        }
        if (isPositiveQuantityInput(el)) {
            const raw = el.value || "";
            const cleaned = sanitizePositiveNumber(raw);
            if (cleaned !== raw) {
                el.value = cleaned;
            }
            const num = parseFloat(cleaned);
            if (!Number.isNaN(num) && num > 0) {
                clearQuantityError(el);
            }
            return;
        }
        if (isDomainAgeInput(el)) {
            checkDomainAgeElement(el);
        }
    },
    true
);

document.addEventListener(
    "change",
    (ev) => {
        const el = ev.target;
        if (isDomainAgeInput(el)) {
            checkDomainAgeElement(el);
            return;
        }
        if (!isPositiveQuantityInput(el)) {
            return;
        }
        const raw = (el.value || "").trim();
        if (!raw) {
            return;
        }
        const num = parseFloat(raw);
        if (Number.isNaN(num) || num <= 0) {
            el.value = "";
            showQuantityError(el, "Zero and negative values are not allowed. Enter a value greater than zero.");
            ev.stopImmediatePropagation();
            ev.preventDefault();
        } else {
            clearQuantityError(el);
        }
    },
    true
);

document.addEventListener(
    "click",
    (ev) => {
        const btn = ev.target && ev.target.closest ? ev.target.closest("button") : null;
        if (!btn) {
            return;
        }
        const isSaveBtn =
            btn.classList.contains("o_form_button_save") ||
            (btn.closest(".modal-footer") && btn.classList.contains("btn-primary") && /save/i.test(btn.textContent || ""));
        if (!isSaveBtn) {
            return;
        }
        const scope = btn.closest(".modal-content") || btn.closest(".o_form_view") || document;
        scope.querySelectorAll(".o_tree_editor_condition input").forEach((inp) => {
            if (isDomainAgeInput(inp)) {
                checkDomainAgeElement(inp);
            }
        });
        scope.querySelectorAll('[name="max_quantity"] input, [name="quantity"] input').forEach((inp) => {
            const raw = (inp.value || "").trim();
            if (raw !== "") {
                const num = parseFloat(raw);
                if (Number.isNaN(num) || num <= 0) {
                    showQuantityError(inp, "Zero and negative values are not allowed. Enter a value greater than zero.");
                }
            }
        });
        const firstErr = scope.querySelector(".rms-age-error, .rms-qty-error");
        if (firstErr) {
            ev.preventDefault();
            ev.stopImmediatePropagation();
            const invalidInput = scope.querySelector("input.is-invalid");
            if (invalidInput && typeof invalidInput.focus === "function") {
                invalidInput.focus();
            }
        }
    },
    true
);
