// Content script bridge on Mentor Connect profile pages.
(function () {
  function markReady() {
    var box = document.getElementById('li-autofill');
    if (box) {
      box.dataset.extReady = '1';
      window.dispatchEvent(new CustomEvent('mc-ext-ready'));
    }
  }

  markReady();
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', markReady);
  }

  window.addEventListener('mc-ext-fetch', function (e) {
    var url = e && e.detail ? e.detail.url : '';
    try {
      chrome.runtime.sendMessage({ action: 'mcFetchLinkedIn', url: url }, function (resp) {
        if (chrome.runtime.lastError) {
          window.dispatchEvent(new CustomEvent('mc-ext-result', {
            detail: { success: false, message: chrome.runtime.lastError.message }
          }));
          return;
        }
        window.dispatchEvent(new CustomEvent('mc-ext-result', {
          detail: resp || { success: false, message: 'No response from extension.' }
        }));
      });
    } catch (err) {
      window.dispatchEvent(new CustomEvent('mc-ext-result', {
        detail: { success: false, message: (err && err.message) || 'Extension communication failed.' }
      }));
    }
  });
})();
