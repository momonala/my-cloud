// The shell's two banners (see templates/base.html).
//
// Two elements, not one: `fatal` holds a standing problem (map init failed)
// that stays up across refreshes, and `error` a per-refresh problem that the
// next successful refresh clears. One shared element can't hold both -- a
// refresh clearing its own error would drop the standing one with it.

const fatalEl = document.getElementById("fatal-banner");
const errorEl = document.getElementById("error-banner");

function show(target, message) {
  target.textContent = message;
  target.hidden = false;
}

export function showError(message) {
  show(errorEl, message);
}

export function clearError() {
  errorEl.hidden = true;
}

export function showFatalError(message) {
  show(fatalEl, message);
}
